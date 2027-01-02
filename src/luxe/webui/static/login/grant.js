'use strict';
// Access by a code from the host's terminal. `$`, `call`, `say` and `act` are in login.js.
// The handle names this page's request to the server. It is kept for a reload and ends with the tab.
const KEPT = 'luxe-access-request';
const POLL_MS = 3000;
let asked = null;  // {request, tag}

function keep(value) {
  asked = value;
  try {
    if (value) sessionStorage.setItem(KEPT, JSON.stringify(value));
    else sessionStorage.removeItem(KEPT);
  } catch (e) { /* no storage: the request then ends with a reload */ }
}
function kept() {
  try {
    const value = JSON.parse(sessionStorage.getItem(KEPT));
    return value && typeof value.request === 'string' && typeof value.tag === 'string' ? value : null;
  } catch (e) { return null; }
}
function showAccess() {
  $('ask-step').hidden = !!asked;
  $('grant-step').hidden = !asked;
  $('access-code').value = '';
  $('tag').textContent = asked ? asked.tag : '';
  $('command').textContent = asked ? 'luxe webui grant ' + asked.tag : '';
}

// ---------- is it still waiting?
async function look() {
  const mine = asked;
  const state = await call('/auth/state', null, mine ? { 'X-Luxe-Request': mine.request } : {});
  if (state.session) {
    keep(null);
    location.replace('/');
  } else if (mine && mine === asked) {
    $('request-state').textContent = state.request === 'granted' ? 'The host has made a code. Type it here.'
      : 'Waiting for the host. A request lasts ten minutes.';
    if (state.request === 'gone') {
      keep(null);
      showAccess();
      say('That request is over. Request access again.', true);
    }
  }
}
setInterval(() => { if (asked && !busy && !document.hidden) look().catch(() => {}); }, POLL_MS);

$('request-access').addEventListener('click', () => act(async () => {
  const { request, tag } = await call('/auth/request', {});
  keep({ request, tag });
  showAccess();
  say('Confirm it on the host.');
  await look();
}));
$('access-form').addEventListener('submit', (event) => {
  event.preventDefault();
  act(async () => {
    try { await call('/auth/grant', { request: asked.request, code: $('access-code').value }); } catch (e) {
      await look().catch(() => {});  // the fifth wrong code ends the request
      throw e;
    }
    keep(null);
    say('Logged in.');
    location.replace('/');
  });
});
$('start-over').addEventListener('click', () => {
  keep(null);
  showAccess();
  say('Request access, then confirm it on the host.');
});

asked = kept();
showAccess();
if (asked) say('Confirm it on the host.');
else if (!$('login')) say('Request access, then confirm it on the host.');
look().catch((e) => say(e.message, true));
