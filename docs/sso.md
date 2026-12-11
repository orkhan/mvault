# Single sign-on (authentik and other OpenID Connect providers)

mVault can let members sign in through an OpenID Connect (OIDC) provider such as [authentik](https://goauthentik.io), Keycloak, Authelia or Zitadel. Password sign-in keeps working alongside it, and the administrator account always uses its password.

## How accounts are matched

A provider account is tied to one mVault member through its OIDC subject (`sub`), not its e-mail address, so **the e-mail addresses in mVault and in the provider do not need to match**.

- **Link from Settings (any e-mail).** Sign in to mVault with your password, open *Settings → Single sign-on*, enter your current password and choose *Link account*. You are sent to the provider (it asks you to sign in again) and come back linked. From then on *Sign in with …* on the sign-in page opens your vault.
- **Same verified e-mail (automatic).** When `MVAULT_OIDC_MATCH_EMAIL` is on (the default) and the provider reports the e-mail as verified (`email_verified: true`), the first single sign-on of a member with the same address links that member automatically. Unverified addresses are never matched.
- **New members (optional).** With `MVAULT_OIDC_CREATE_USERS=true`, a provider account that matches no member gets a new member account without a password. Such a member cannot use actions that ask for the current password (changing the e-mail, linking, exporting all data) until an administrator sets them a password. Off by default: membership stays admin-managed.

One provider account links to one member. *Unlink* in Settings (with your current password) removes the link. Administrators never sign in through single sign-on, and an administrator's e-mail is never matched.

## Set up authentik

1. In authentik, create an **OAuth2/OpenID Provider** (*Applications → Providers → Create*):
   - **Client type:** Confidential.
   - **Redirect URIs:** `strict` — `https://vault.example.com/auth/oidc/callback/` (your `MVAULT_BASE_URL` followed by `/auth/oidc/callback/`).
   - **Scopes:** `openid`, `email`, `profile` (the default mappings).
   - **Signing key:** any, for example *authentik Self-signed Certificate*.
   - Note the **Client ID** and **Client Secret**.
2. Create an **Application** with slug `mvault` that uses this provider. Restrict who may use it with a policy or group binding if you like.
3. Configure mVault and restart it:

   ```bash
   MVAULT_OIDC_ISSUER=https://auth.example.com/application/o/mvault/
   MVAULT_OIDC_CLIENT_ID=<client id>
   MVAULT_OIDC_CLIENT_SECRET=<client secret>   # or MVAULT_OIDC_CLIENT_SECRET_FILE
   MVAULT_OIDC_PROVIDER_NAME=authentik
   ```

4. Run `manage.py check_config`: it reports `Single sign-on: authentik at …` and `discovery: ok` when mVault can reach the provider. The mVault container must resolve and reach the provider's public address, and trust its certificate.

Other providers work the same way: the issuer is the URL whose `/.well-known/openid-configuration` serves the discovery document.

## Security notes

- The flow is the authorization code flow with PKCE (`S256`), a one-time `state` and a `nonce`. mVault is a confidential client and takes the ID token directly from the provider's token endpoint over verified TLS, so it checks the token's issuer, audience, expiry and nonce rather than its signature (OpenID Connect Core 3.1.3.7). Provider endpoints must be `https`.
- A linked provider account can open the member's vault without the mVault password. Protect the provider account (strong password, MFA in authentik) accordingly. Linking and unlinking ask for the current mVault password, so a borrowed session cannot add a provider account; both are written to the activity log, and single sign-on sign-ins are logged as `login` with method `sso`.
- The stored subject (`User.oidc_subject`) is an opaque provider identifier, kept as plain, non-secret metadata.
- `MVAULT_OIDC_VERIFY_TLS=false` turns off certificate checks for a provider with a private CA. Prefer adding the CA to the container instead; with checks off, someone on the network path could impersonate the provider.
- Signing out of mVault does not sign you out of the provider.
