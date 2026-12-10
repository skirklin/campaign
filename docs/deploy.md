# Deploying to the internet

This runs the web UI at `https://campaign.kirkl.in` on the homelab cluster.

- **Hosting** follows the `werewolf` pattern: this repo publishes an image to
  GHCR, the cluster runs it with a persistent volume, and the homelab Caddy
  proxies a public hostname to it.
- **Its own namespace:** it runs in a `campaign` namespace, the "tenant"
  layout the homelab repo's `infra/EXTERNAL.md` describes. Homelab owns the
  envelope: the namespace, its quota and default limits, the `deployer`
  ServiceAccount CI uses, and the Caddy route
  (`infra/k8s/tenants/campaign.yaml`, `infra/k8s/caddy.yaml`). This repo
  owns what runs inside it: the Deployment, Service, PVC and the app's
  ServiceAccount.
- **Sign-in** is Google, and invite-only. People join a campaign through an
  invite link, as a DM or a player, and the app's users and memberships
  live in its database, not in config.

```
browser ──https──▶ Caddy (homelab ns, Let's Encrypt) ──▶ campaign.campaign.svc:8000 ──▶ /data (PVC)
                                                          └─ Google sign-in, invite-only
GitHub Actions: push to main ─▶ test ─▶ ghcr.io/skirklin/campaign:sha-…
                                         └──────────▶ deploy (kubectl apply -k, as `deployer`)
```

## What's protected, and how

- **Everything requires a signed-in user.** That covers every page,
  `/api/*` and `/static/*`; only `/auth/*`, `/invite/*` and `/healthz` are
  open. A Google account that isn't a user and has no valid invite is
  turned away. Users are looked up on every request, so removing someone
  locks them out immediately.
- **The MCP endpoint takes bearer tokens instead.** `/mcp` and its OAuth
  endpoints (`/.well-known/oauth-*`, `/authorize`, `/token`, `/register`,
  `/revoke`) skip the session check, because apps call them from elsewhere.
  `/mcp` refuses anything without a valid access token issued for it, and
  the only way to get one is the consent page, which needs your session
  and shows which app and redirect host is asking. The page can't be
  framed. Tokens are stored hashed, expire, rotate, and are revoked when
  you disconnect the app or the user is removed.
- **Every campaign checks membership.** A campaign you don't belong to
  looks like it doesn't exist. Players see only what the party knows,
  including names and search results, and viewers can't change anything.
- **Invite links** expire (1-90 days, 7 by default) and have a use limit
  (1 by default). They can be tied to one Google account and revoked. Only
  a hash of each link is stored, so a link is shown once, when it's made.
- **The sign-in flow** is OpenID Connect with PKCE, state and nonce. The
  session is a signed `__Host-` cookie: HttpOnly, Secure, SameSite=Lax,
  lasting 30 days. Requests that change data from another site are refused.
- **It refuses to run unprotected.** The server won't listen on anything but
  localhost unless sign-in is configured or `--no-auth` is passed.
- **The container is locked down.** It runs as a non-root user with a
  read-only root filesystem and no token for the cluster's API. Its only
  token is good for the Claude API alone (see below). The `deployer`
  account that CI uses can manage Deployments, Services, PVCs and
  ServiceAccounts and read pods and logs, in this namespace only. It can't
  read Secrets.
- **No Claude API key exists.** The app signs in with workload identity
  federation: Kubernetes gives the pod a token for its `campaign`
  ServiceAccount, meant for `https://api.anthropic.com` and good for ten
  minutes, and the app trades it for an Anthropic token that lasts minutes.
  Nothing long-lived can leak, and there's nothing to rotate.

## One-time setup

### 1. Google OAuth client

In [Google Cloud Console](https://console.cloud.google.com/) → APIs & Services:

1. **OAuth consent screen**: choose External, give the app a name, and add
   your address as a test user, or publish the app. It asks only for
   `openid email`, so publishing needs no verification.
2. **Credentials → Create credentials → OAuth client ID**: choose "Web
   application" and set the authorized redirect URI to
   `https://campaign.kirkl.in/auth/callback`.
3. Keep the client ID and secret for step 2.

### 2. The app's settings and credentials

Settings live in two places:

- **In `deploy/k8s/deployment.yaml`**, committed, like your other apps'
  plain `env` values: `CAMPAIGN_AUTH`, `CAMPAIGN_PUBLIC_URL` and
  `GOOGLE_CLIENT_ID`. Replace the `REPLACE_ME` client ID before the first
  deploy.
- **In the `campaign-secrets` Secret**, created by hand, for the
  credentials:

  | Key | Value |
  |---|---|
  | `GOOGLE_CLIENT_SECRET` | from step 1 |
  | `CAMPAIGN_SESSION_SECRET` | `openssl rand -hex 32`; changing it signs everyone out |

  The Secret is per namespace, so `campaign` can't share the homelab's
  `api-secrets`.

The `campaign` namespace comes from the homelab repo, so it must be deployed
there first. Then, on the VPS, copy the template:

```bash
cp deploy/k8s/secrets.env.example deploy/k8s/secrets.env
```

Fill in `deploy/k8s/secrets.env` (it's gitignored), then create the Secret:

```bash
kubectl -n campaign create secret generic campaign-secrets --from-env-file=deploy/k8s/secrets.env
```

Create it before the first deploy: the pod can't start without it. To change a credential later, edit
the file and re-create the Secret:

```bash
kubectl -n campaign create secret generic campaign-secrets --from-env-file=deploy/k8s/secrets.env --dry-run=client -o yaml | kubectl apply -f -
```

Then restart:

```bash
kubectl -n campaign rollout restart deployment/campaign
```

### 2b. The Claude API: workload identity federation

The app has no API key. Anthropic trusts the cluster's signature on the
pod's ServiceAccount token instead. Setting that up, once:

1. **Give the cluster an issuer of its own.** By default k3s signs tokens
   as `https://kubernetes.default.svc.cluster.local`, a name every cluster
   shares and the Console won't take. In `/etc/rancher/k3s/config.yaml`
   on the VPS:

   ```yaml
   kube-apiserver-arg:
     - service-account-issuer=https://k8s.kirkl.in
     - service-account-issuer=https://kubernetes.default.svc.cluster.local
   ```

   New tokens are signed as the first; the second keeps tokens already
   handed out valid until the kubelet renews them. Restart k3s
   (`sudo systemctl restart k3s`) and check
   `kubectl get --raw /.well-known/openid-configuration | jq -r .issuer`.
2. **Register it in the Claude Console**: Settings → Workload identity
   federation → Connect workload → Kubernetes.
   - **Issuer URL** `https://k8s.kirkl.in`, exactly the tokens' `iss`.
   - **JWKS source: inline**, pasting `kubectl get --raw /openid/v1/jwks | jq .keys`.
     Anthropic never calls the cluster, whose API isn't open to it.
   - **Service account** `campaign-app`, role `developer`, a member of the
     app's workspace, so its spending is separate.
   - **Rule:** subject `system:serviceaccount:campaign:campaign` (exact),
     audience `https://api.anthropic.com`, scope `workspace:inference`, the
     app's workspace only, token lifetime 600 s. That must be at least the
     projected token's `expirationSeconds` (600 in `deployment.yaml`).
     Anthropic takes each Kubernetes token once (the issuer's `check_jti`,
     on by default; a second trade is refused as `jti_reused`), so the app
     trades each one once and lives on what it gave until the kubelet
     writes the next, eight minutes in (`signin.py`). A trade lasts at
     least as long as the token it used, so the next is always there in
     time.
3. **Put the rule's IDs in `deployment.yaml`**: `ANTHROPIC_FEDERATION_RULE_ID`,
   `ANTHROPIC_ORGANIZATION_ID` and `ANTHROPIC_WORKSPACE_ID`. They're not
   secrets. `ANTHROPIC_API_KEY` must not be set anywhere the pod can see:
   the SDK prefers a key and would never use federation.

The Console's **Authentication history** tab shows every exchange, and why
one was refused.

**If the cluster's signing key changes** (`/var/lib/rancher/k3s/server/tls/service.key`;
k3s doesn't rotate it on its own), every exchange fails until the issuer
has the new keys: paste `kubectl get --raw /openid/v1/jwks | jq .keys`
into it again.

**Each token is taken once.** Kubernetes puts a unique `jti` in each
token, and Anthropic refuses one it has already exchanged. That's why the
whole process shares one API client (`budget.client()`): it exchanges the
token once and renews the Anthropic token as it runs out, by which time the
kubelet has written a fresh one.

### 3. Make yourself the first admin

After the first deploy (steps 4-6, then [Releasing](#releasing)), add yourself from inside it:

```bash
kubectl -n campaign exec deploy/campaign -- campaign users add you@gmail.com --admin --claim-unowned
```

- **`--admin`** gives you the admin page (users, app invites).
- **`--claim-unowned`** makes you the owner of any campaign nobody owns
  yet, such as campaigns carried over from local use.

After that, everyone else arrives by invite (see
[Inviting people](#inviting-people)).

### 4. The image

The first push to `main` publishes `ghcr.io/skirklin/campaign`. GHCR
packages start private: either make it public (the package's settings
page → Change visibility), as werewolf's is, or add an `imagePullSecret`
to the Deployment.

### 5. Homelab

The homelab repo provides the namespace and its quota (one PVC of up to
2 GiB; ephemeral storage counted, with defaults from a LimitRange), the
`deployer` ServiceAccount and its token (allowed to manage ServiceAccounts
too, for the app's own), and the Caddy route for
`campaign.kirkl.in` with a 200 MB upload cap. See `campaign` in its
`infra/EXTERNAL.md`. DNS needs nothing: the `*.kirkl.in` wildcard covers
it, and Caddy gets the certificate itself.

A manifest here that outgrows the envelope (a second PVC, a bigger one,
another kind of object the deployer can't create) needs a homelab change
first.

### 6. GitHub (this repo → Settings)

- **Environments → New environment `production`.** Optionally require your
  approval before each deploy.
- **Secrets** (on the environment, or the repo):
  - `KUBE_SERVER`: the API server URL. `https://k8s.kirkl.in` works: Caddy
    passes bearer tokens through, and the apiserver checks them.
  - `KUBE_TOKEN`: the deployer's token:

    ```bash
    kubectl -n campaign get secret deployer-token -o jsonpath='{.data.token}' | base64 -d
    ```
- **Variables:**
  - `DEPLOY_ENABLED` = `true`
  - `PUBLIC_URL` = `https://campaign.kirkl.in`

## Inviting people

- **To a campaign:** open the campaign's **Members** tab. Choose a role
  (DM sees everything; player sees what the party knows) and access
  (editor can change things; viewer can only look), then send the link.
  It's shown once. Owners can change anyone's role or access later,
  remove members, and revoke unused links; anyone can leave.
- **To the app:** the **Admin** page makes invites that grant access
  without a campaign, so someone can start their own. It also lists users,
  removes them (signing them out at once) and makes admins.
- **From the command line**, for when you're at a terminal:

  ```bash
  kubectl -n campaign exec deploy/campaign -- campaign invite -c curse-of-strahd --role player --access viewer
  ```

  Add `--email` to tie the link to one Google account, and `--days` or
  `--uses` to change its limits.

**Character sheets** belong to one campaign and to the person who made
them. Everyone in the campaign can read a sheet; its owner and the
campaign's DMs (with editor access) can change it. Copying a sheet to
another campaign needs edit rights on it and membership of the target.

## Releasing

**Merging to `main` deploys.** The Release workflow tests, builds and
pushes the image, applies `deploy/k8s` with the image pinned to that
digest, waits for the rollout, and checks through the public URL that
`/healthz` reports the commit it built. Manifest changes ship the same
way. Running the workflow by hand from the Actions tab redeploys; a `v*`
tag also deploys, if you want to mark a version.

**Which version is running:** `/healthz` (open, no sign-in) answers with
the full `commit` hash the image was built from, the `schema_version` and
when the server `started_at`. Over MCP, the `server_version` tool says the
same, and the admin's campaigns page shows the short hash.

**Rollback:** revert the commit on `main`, or run the workflow by hand on
an older tag. For something immediate, point the Deployment at an earlier
image:

```bash
kubectl -n campaign set image deployment/campaign campaign=ghcr.io/skirklin/campaign:sha-<commit>
```

## Data

- **Where it lives:** everything is on the `campaign-data` volume: the
  database, original uploads, and its snapshots in `backups/`.
- **Nightly snapshots:** once a day the server takes a consistent copy of
  the database while it runs, gzipped, as `backups/nightly-<date>.db.gz`,
  and keeps the last seven (`backups.py`). They undo a mistake or a broken
  upgrade, but they're on the same volume, so they don't survive losing it.
  Keep a copy elsewhere:
  - **By hand:** the Admin page lists them and downloads the newest.
  - **Automatically:** put a random `CAMPAIGN_BACKUP_TOKEN` in the
    `campaign-secrets` Secret (`openssl rand -hex 32`, see step 2) and
    restart. A job anywhere can then fetch the newest snapshot, for
    example the homelab's nightly off-site sync:

    ```bash
    curl -sf -H "Authorization: Bearer $CAMPAIGN_BACKUP_TOKEN" \
      http://campaign.campaign.svc.cluster.local:8000/backups/latest -o campaign-$(date -u +%Y%m%d).db.gz
    ```

    Without the token set, that address answers 404.
- **Restoring:** scale the deployment to 0, put the snapshot in place on the
  volume (`gunzip -c nightly-<date>.db.gz > /data/campaign.db`, from a pod
  that mounts it), and scale back to 1. The uploaded originals in `blobs/`
  aren't in the snapshot; the database holds everything the app reads from
  them.
- **What redeploys keep:** everything. A schema change upgrades the database
  in place, after a snapshot, when it comes with a step for the deployed
  version (`UPGRADES` in `db.py`); see the README.
- **Deploys don't take the site down.** One replica normally; during a
  deploy the new pod starts beside the old one, takes traffic once it's
  ready, and then the old one finishes its requests and stops. For those
  seconds both use the SQLite database on the volume, which SQLite's locking
  handles. Background work takes a lease (only one copy runs the digest
  loop) and is resumable, so nothing is lost or done twice. An upgrade runs
  while the old pod is still serving, so it shouldn't remove anything the old
  code reads; drop such things in the release after.
