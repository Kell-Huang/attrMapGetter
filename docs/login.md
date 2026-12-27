# Sign-in and session handling

## Sign in (GUI)

Click **Sign in**, enter email + password, then the
authenticator OTP. Press **Enter** to submit the active step from any
field (or from the verification-method picker); validation errors
highlight the failing field. If the platform's suspicious-login
protection forces a password reset (Keycloak `UPDATE_PASSWORD`), the
dialog switches to a **Reset password** panel; enter and confirm the
new password to continue. Keep **Remember password on this computer**
checked to store the password encrypted with Windows DPAPI in
`config/saved_login.json` (the new password replaces the old one after
a reset); it is pre-filled on the next login. Uncheck it on a
successful login to delete the saved password. The dialog's dark brand
rail tracks the current step and its OTP field accepts codes with or
without spaces. Sign-in starts and is verified on the dataflow root
(`endpoints.login_default_url`, default
`https://dataflow.productsup.com/`), independent of any selected or
existing channel. After Keycloak authentication, landing on any
non-auth ProductsUp page (HTTP < 500, no Keycloak login form) with a
Dataflow session cookie (`PHPSESSID`) saves the session; Keycloak
cookies alone are not accepted and overview page markers are not
required. If the landing page returns HTTP 401/403/404 while `PHPSESSID`
is present, the cookies are still saved and the message notes the
limited access (`Signed in, but landing page returned HTTP <code> (no
access to <url>)`); without any login cookie the error is `Signed in,
but no access to <url> (HTTP <code>)`, and with Keycloak cookies but no
`PHPSESSID` it is `Signed in, but no dataflow session cookie was set
(<url>, HTTP <code>)`; any other landing without `PHPSESSID` reports
`Not authenticated yet: no session cookie after loading <url>`.
Wrong passwords, unfinished OTP and password-reset steps stay on the
auth host and are reported as before.

## Session failure handling

Saved cookie `expires` values are not used to
block Start or print expiry warnings (the client-side value does not
predict server-side session validity; `core/session.py` expiry helpers
remain diagnostic only). When a run actually hits an auth failure —
channel errors with 401/403/unauthorized, or focus/overview warnings
about a login redirect/session expired — the GUI asks **Sign in again
now?** at the end of the run; the CLI prints no session-cookie notice.
