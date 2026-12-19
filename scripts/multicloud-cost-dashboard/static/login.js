'use strict';
// Sign-in logic ported from the Cost Continuum dashboard (frontend/app.js, viewLogin):
// Cognito SignUp -> ConfirmSignUp (emailed code, Resend code) -> InitiateAuth (USER_PASSWORD_AUTH).
// The only addition: the tokens are handed to the server (/auth/session), which keeps them in
// HttpOnly cookies so every dashboard page and API call is authenticated.
(function () {
  const cfg = JSON.parse(document.getElementById('auth-config').textContent);
  const $ = (sel) => document.querySelector(sel);
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  async function cognito(target, body) {
    const res = await fetch(`https://cognito-idp.${cfg.region}.amazonaws.com/`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-amz-json-1.1', 'X-Amz-Target': `AWSCognitoIdentityProviderService.${target}` },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.message || 'Request failed');
      err.code = (data.__type || '').split('#').pop();
      throw err;
    }
    return data;
  }

  function friendlyAuthError(e) {
    const map = {
      NotAuthorizedException: 'Incorrect email or password.',
      UserNotConfirmedException: 'Please confirm your email first.',
      UsernameExistsException: 'An account with this email already exists.',
      CodeMismatchException: 'That confirmation code is not correct.',
      ExpiredCodeException: 'That code expired. Request a new one.',
      InvalidPasswordException: 'Password must be 12+ characters with upper case, lower case and a number.',
      LimitExceededException: 'Too many attempts. Try again later.',
      UserLambdaValidationException: 'Sign-up is not allowed for this email address.',
    };
    return map[e.code] || e.message || 'Something went wrong.';
  }

  async function startSession(result) {
    const a = result.AuthenticationResult;
    if (!a) throw new Error('This account needs an additional sign-in step that the dashboard does not support.');
    const res = await fetch('/auth/session', {
      method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ idToken: a.IdToken, refreshToken: a.RefreshToken, next: cfg.next }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.message || 'Sign-in could not be completed.');
    location.replace(data.next || '/');
  }

  function viewLogin(mode = 'signin', email = '', note = '') {
    const confirm = mode === 'confirm';
    const signup = mode === 'signup';
    document.title = `${confirm ? 'Confirm your email' : signup ? 'Create account' : 'Sign in'} - Multi-Cloud Cost Optimization`;
    $('#card').innerHTML = `
      <h2>${confirm ? 'Confirm your email' : signup ? 'Create account' : 'Sign in'}</h2>
      <p class="hint">View live AWS and Azure cost, optimization, governance and carbon data.</p>
      <form id="authform" novalidate>
        <label for="email">Email</label>
        <input id="email" type="email" autocomplete="username" required value="${esc(email)}">
        ${confirm ? `<label for="code">Confirmation code (check your email)</label><input id="code" inputmode="numeric" autocomplete="one-time-code" required>`
        : `<label for="password">Password</label><input id="password" type="password" autocomplete="${signup ? 'new-password' : 'current-password'}" required minlength="${signup ? 12 : 1}">
           ${signup ? '<p class="hint">At least 12 characters with upper case, lower case and a number.</p>' : ''}`}
        <button class="btn-refresh primary" type="submit">${confirm ? 'Confirm' : signup ? 'Sign up' : 'Sign in'}</button>
        <div id="msg" role="alert" class="${note ? 'info' : 'error'}">${esc(note)}</div>
      </form>
      <p class="hint">
        ${confirm ? '<button class="link" id="resend" type="button">Resend code</button>' : ''}
        ${mode === 'signin' ? '<button class="link" id="tosignup" type="button">Create an account</button>' : '<button class="link" id="tosignin" type="button">Back to sign in</button>'}
      </p>`;
    const msg = (t, ok) => { const m = $('#msg'); m.textContent = t; m.className = ok ? 'info' : 'error'; };
    const go = (m, e, n) => viewLogin(m, e, n);
    const emailVal = () => $('#email').value.trim().toLowerCase();
    if ($('#tosignup')) $('#tosignup').addEventListener('click', () => go('signup', emailVal()));
    if ($('#tosignin')) $('#tosignin').addEventListener('click', () => go('signin', emailVal()));
    if ($('#resend')) $('#resend').addEventListener('click', async () => {
      try { await cognito('ResendConfirmationCode', { ClientId: cfg.clientId, Username: emailVal() }); msg('A new code was sent.', true); }
      catch (e) { msg(friendlyAuthError(e)); }
    });
    $('#authform').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const em = emailVal();
      const button = ev.target.querySelector('button[type=submit]');
      button.disabled = true;
      try {
        if (confirm) {
          await cognito('ConfirmSignUp', { ClientId: cfg.clientId, Username: em, ConfirmationCode: $('#code').value.trim() });
          go('signin', em, 'Email confirmed. Please sign in.');
        } else if (signup) {
          await cognito('SignUp', { ClientId: cfg.clientId, Username: em, Password: $('#password').value, UserAttributes: [{ Name: 'email', Value: em }] });
          go('confirm', em, 'We sent a confirmation code to your email.');
        } else {
          const r = await cognito('InitiateAuth', {
            AuthFlow: 'USER_PASSWORD_AUTH', ClientId: cfg.clientId,
            AuthParameters: { USERNAME: em, PASSWORD: $('#password').value },
          });
          await startSession(r);
        }
      } catch (e) {
        button.disabled = false;
        if (e.code === 'UserNotConfirmedException') go('confirm', em, 'Please enter the code we emailed you.');
        else msg(friendlyAuthError(e));
      }
    });
    $('#email').focus();
  }

  viewLogin();
})();
