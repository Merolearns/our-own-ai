# Scoopy Google Sign-In — Setup Packet (ready to execute)

Status: code is built and deployed; the "Continue with Google"
button stays hidden until the two env vars below exist. Creating
the OAuth client is the one step that needs the owner's Google
account (about 10 minutes in Google Cloud Console). Everything
after that is mechanical and listed here in order.

## Step 1 — Create the OAuth client (owner's Google account)

1. Open Google Cloud Console → APIs & Services → Credentials,
   signed in as merolearns@gmail.com.
2. Create credentials → OAuth client ID → Application type:
   Web application. Name: `scoopy-support`.
3. Authorized redirect URIs (add both; keep the first until the
   custom-domain cutover completes):
   - `https://scoopy.40.160.149.104.nip.io/auth/google/callback`
   - `https://support.scoopydoog.com/auth/google/callback`
4. If asked for an OAuth consent screen first: External, app
   name "Scoopy Doog support", support email
   service@scoopydoog.com, scopes: email + profile only. Test
   users: add merolearns@gmail.com (or publish the app; with
   email/profile scopes only, publishing needs no review).
5. Copy the Client ID and Client secret from the creation dialog.
   They go into the VPS `.env` in Step 2 — never into chat, the
   repo, or any file in this workspace.

## Step 2 — Put the credentials on the VPS (mechanical)

Add two lines to `/srv/agent-platform/.env` (mode 600):

```
GOOGLE_OAUTH_CLIENT_ID=<client id>
GOOGLE_OAUTH_CLIENT_SECRET=<client secret>
```

Then restart the app container (`docker compose up -d` in
`/srv/agent-platform` or a redeploy). The Scoopy login page
shows "Continue with Google" once both vars are present.

Deploy caveat: the deploy workflow writes `.env` from a fixed
secret list that excludes the Google pair, so a later deploy
wipes them. Durable fix (do once, with Step 2): add repo
secrets `GOOGLE_OAUTH_CLIENT_ID` + `GOOGLE_OAUTH_CLIENT_SECRET`
and the two matching lines in the workflow's env step (workflow
files go through the GitHub web UI; the API push route cannot
write `.github/`).

## Step 3 — Verify (firsthand, in order)

1. `https://scoopy.40.160.149.104.nip.io/login` shows
   "Continue with Google".
2. Full round trip with a real Google account: consent →
   callback → signed-in chat; sidebar shows the account.
3. The PBKDF2 username/password path still works (regression).
4. Deploy smoke stays green (it exercises the password path).
5. After the domain cutover: repeat 1-2 on
   `https://support.scoopydoog.com/login`.

## Notes

- Google sign-in is Scoopy-only. Parcelco keeps demo
  username/password accounts; the sales agent stays anonymous.
- No Google API beyond the OAuth endpoints is called; no
  billing is involved.
- Rollback: remove the two env vars and restart; the button
  hides itself and password sign-in is unaffected.
