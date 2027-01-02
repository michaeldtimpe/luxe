'use strict';
// The login page: what every method needs, and the login with a key. The code from the host's terminal is in grant.js,
// which loads after this file. Server data only ever becomes text. Each WebAuthn call hangs on
// its own button, because a browser may refuse one that does not come from a click.
const $ = (id) => document.getElementById(id);
let busy = false;
let enrolling = null;  // {kind, label, grant, touch, create}: what the steps have brought so far

// ---------- server
async function call(url, body, headers) {
  const options = !body ? { headers } : { method: 'POST', body: JSON.stringify(body),
    headers: { 'Content-Type': 'application/json', 'X-Luxe-Webui': '1' } };
  let answer, data;
  try { answer = await fetch(url, options); } catch (e) { throw new Error('The server did not answer.'); }
  try { data = await answer.json(); } catch (e) { throw new Error('The server answered ' + answer.status + '.'); }
  if (!answer.ok) throw new Error(data.error || 'The server answered ' + answer.status + '.');
  return data;
}
function say(text, bad) {
  $('message').textContent = text;
  $('message').className = bad ? 'bad' : '';
}

// ---------- the key
const toBytes = (s) => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/')), (c) => c.charCodeAt(0));
const toText = (b) => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
const withIds = (list) => list.map((c) => ({ ...c, id: toBytes(c.id) }));
async function key(use) {
  try { return await use(); } catch (e) {
    if (e.name === 'InvalidStateError') throw new Error('This key is already enrolled.');
    if (e.name === 'NotAllowedError') throw new Error('The key was not used in time, is not enrolled, or the request was cancelled.');
    throw new Error('The browser could not use the key (' + e.name + ').');
  }
}
async function touch({ cid, publicKey: o }) {
  const a = await key(() => navigator.credentials.get({ publicKey: {
    ...o, challenge: toBytes(o.challenge), allowCredentials: withIds(o.allowCredentials) } }));
  return { cid, id: toText(a.rawId), signature: toText(a.response.signature),
    authenticatorData: toText(a.response.authenticatorData), clientDataJSON: toText(a.response.clientDataJSON) };
}
async function create({ cid, publicKey: o }) {
  const a = await key(() => navigator.credentials.create({ publicKey: {
    ...o, challenge: toBytes(o.challenge), user: { ...o.user, id: toBytes(o.user.id) },
    excludeCredentials: withIds(o.excludeCredentials) } }));
  return { cid, attestationObject: toText(a.response.attestationObject), clientDataJSON: toText(a.response.clientDataJSON),
    transports: a.response.getTransports ? a.response.getTransports() : [] };
}

// ---------- one action at a time; its result stays on the page until the next one
async function act(work) {
  if (busy) return;
  busy = true;
  for (const e of document.querySelectorAll('button, input')) e.disabled = true;
  try { await work(); } catch (e) { say(e.message, true); }
  busy = false;
  for (const e of document.querySelectorAll('button, input')) e.disabled = false;
}

const login = (button) => act(async () => {
  say('Asking the server.');
  const options = await call('/auth/login/options', { with: button });
  say(button === 'key' ? 'Touch your security key.' : 'Confirm on this device.');
  await call('/auth/login', { with: button, ...await touch(options) });
  say('Logged in.');
  location.replace('/');
});

// ---------- enrollment. The server drops the grant when a step fails there; a cancelled dialog can be tried again.
function showStep(id) {
  for (const step of ['code-step', 'touch-step', 'create-step']) $(step).hidden = step !== id;
}
async function send(url, body) {
  try { return await call(url, body); } catch (e) {
    showStep('code-step');
    throw e;
  }
}
async function readyToCreate() {
  enrolling.create = await send('/auth/enroll/options', { grant: enrolling.grant });
  $('create-step').textContent = enrolling.kind === 'device' ? 'Create the passkey on this device' : 'Touch the new security key';
  showStep('create-step');
  say('One step is left. The whole enrollment has two minutes.');
}
function listen() {
  $('code-step').addEventListener('submit', (event) => {
    event.preventDefault();
    act(async () => {
      const { kind, label } = enrolling;
      const answer = await send('/auth/enroll/start', { code: $('code').value, kind, label });
      $('code').value = '';
      enrolling = { kind, label, grant: answer.grant, touch: answer.authorize };
      if (!answer.authorize) return readyToCreate();
      showStep('touch-step');
      say('The code is right. Now touch a security key that is already enrolled.');
    });
  });
  $('touch-step').addEventListener('click', () => act(async () => {
    const touched = await touch(enrolling.touch);
    await send('/auth/enroll/authorize', { grant: enrolling.grant, ...touched });
    await readyToCreate();
  }));
  $('create-step').addEventListener('click', () => act(async () => {
    const made = await create(enrolling.create);
    const done = await send('/auth/enroll/finish', { grant: enrolling.grant, ...made });
    await start();
    say('"' + done.label + '" is enrolled. You can log in with it now.');
  }));
  $('with-key').addEventListener('click', () => login('key'));
  $('with-device').addEventListener('click', () => login('device'));
}

// ---------- what to show
async function start() {
  const state = await call('/auth/state');
  if (state.session) return location.replace('/');
  const { enrolled, window: open } = state;
  const able = !!(window.PublicKeyCredential && navigator.credentials);
  $('login').hidden = !able || !(enrolled.key || enrolled.device);
  $('with-key').hidden = !enrolled.key;
  $('with-device').hidden = !enrolled.device;
  $('enroll').hidden = !able || !open;
  if (open) {
    enrolling = { kind: open.kind, label: open.label };
    $('what').textContent = 'The host is waiting for ' + (open.kind === 'device' ? 'a passkey of this device' : 'a security key')
      + ', to be called "' + open.label + '".';
    showStep('code-step');
  }
  const others = !!state.methods;  // only there when the key is not the one way in
  if (others && !(able && (enrolled.key || enrolled.device))) say('Request access, then confirm it on the host.');
  else if (others) say('Request access, or log in with:');
  else if (!able) say('This browser cannot use security keys.', true);
  else if (enrolled.key || enrolled.device) say('Log in with:');
  else if (open) say('No key is enrolled yet.');
  else say('No key is enrolled. Run this on the host, then reload this page: luxe webui keys add --label NAME');
}
if ($('login')) {  // not on the page when login with a key is off
  listen();
  start().catch((e) => say(e.message, true));
}
