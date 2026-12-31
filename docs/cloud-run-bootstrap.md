# First-time Cloud Run bootstrap

The [deploy workflow](deployment.md#automatic-cloud-run-deployment) only upgrades an
existing service; it never creates infrastructure, a database or the first revision. It is
**Google Cloud-specific**. On any other host, run the API from the
[local installation](deployment.md#new-installation) or the
[container image](../server/containers/README.md) under your own supervisor and upgrade it
through the [compatible-upgrade procedure](deployment.md#standing-authority-for-compatible-upgrades).

Creating these resources is a new service and credential scope, so it needs an explicit
owner decision and is done once by an operator, never by an agent. Every `<placeholder>` is
operator-chosen and stays in private configuration; keep generated passwords and tokens in
Secret Manager only. Commands are bash. Choose a commit on `main` as `<commit>` (full SHA).

1. **Project and APIs.** In `<project>`, enable `run`, `sqladmin`, `artifactregistry`,
   `secretmanager`, `iam`, `iamcredentials` and `sts`
   (`gcloud services enable <api>.googleapis.com`).
2. **Artifact Registry.** `gcloud artifacts repositories create <repo> --repository-format
   docker --location <region>`. `PHALANX_DEPLOY_IMAGE` is
   `<region>-docker.pkg.dev/<project>/<repo>/<image>` without a tag.
3. **Cloud SQL.** Create a PostgreSQL 17 instance sized for the
   [connection budget](../server/containers/README.md#hosting-boundary), a dedicated empty
   database and an admin login (`gcloud sql instances create <instance> --database-version
   POSTGRES_17 --region <region> ...`, `gcloud sql databases create <database>`,
   `gcloud sql users create <admin-user>`). Through the Cloud SQL Auth Proxy on loopback, run
   the [native admin](../server/internal/postgres/README.md#explicit-native-command) built from `<commit>`:
   `phalanx-postgres initialize` with a private `sslmode=disable` loopback DSN for
   `<admin-user>`. Then, as `<admin-user>` in SQL, run `CREATE ROLE <runtime-user> LOGIN
   PASSWORD '<generated>'` (not `gcloud sql users create`, which grants
   `cloudsqlsuperuser`), grant it `CONNECT` on the database and apply the
   [runtime grants](../server/internal/postgres/README.md#roles-and-grants).
4. **Secrets.** Create Secret Manager secrets for `PHALANX_OWNER_TOKEN` and
   `PHALANX_RUNNER_TOKEN` (distinct, at least 32 URL-safe characters each), the optional
   non-owner probe credential, and `PHALANX_POSTGRES_DSN` for the runtime role over the
   Cloud SQL socket:
   `postgres://<runtime-user>:<url-encoded-password>@/<database>?host=%2Fcloudsql%2F<project>%3A<region>%3A<instance>&sslmode=disable`.
5. **Service accounts.** Create no keys for either account.
   - Runtime `<runtime-sa>`: `roles/cloudsql.client` on the project and
     `roles/secretmanager.secretAccessor` on the DSN, token and any
     [Google sign-in](google-sign-in.md) secrets.
   - Deploy `<deploy-sa>`: `roles/run.developer` on the project,
     `roles/iam.serviceAccountUser` on `<runtime-sa>`, `roles/artifactregistry.writer` on
     `<repo>`, `roles/secretmanager.secretAccessor` on the probe secret only, and a custom
     project role holding `cloudsql.backupRuns.create`, `cloudsql.backupRuns.get`,
     `cloudsql.backupRuns.list` and `cloudsql.instances.get`. Grant nothing else.
6. **Workload Identity Federation.** Create a pool and a GitHub OIDC provider restricted to
   this repository's `main` (`workflow_run` jobs present the default branch ref), and let
   only that repository impersonate the deploy account:

   ```sh
   gcloud iam workload-identity-pools create <pool> --location global
   gcloud iam workload-identity-pools providers create-oidc <provider> --location global \
     --workload-identity-pool <pool> --issuer-uri https://token.actions.githubusercontent.com \
     --attribute-mapping google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref \
     --attribute-condition "assertion.repository == '<owner>/<repo-name>' && assertion.ref == 'refs/heads/main'"
   gcloud iam service-accounts add-iam-policy-binding <deploy-sa> --role roles/iam.workloadIdentityUser \
     --member "principalSet://iam.googleapis.com/projects/<project-number>/locations/global/workloadIdentityPools/<pool>/attribute.repository/<owner>/<repo-name>"
   ```

   `PHALANX_DEPLOY_WIF_PROVIDER` is
   `projects/<project-number>/locations/global/workloadIdentityPools/<pool>/providers/<provider>`
   and `PHALANX_DEPLOY_SERVICE_ACCOUNT` is `<deploy-sa>`'s email.
7. **Initial revision.** Build the `api` image from `<commit>` with the workflow's
   `docker build` arguments (including `--build-arg REVISION=<commit>`), push it to
   `PHALANX_DEPLOY_IMAGE` and confirm `docker run --rm <digest> --version` reports
   `"revision": "<commit>"`. Then create the service from that digest:

   ```sh
   gcloud run deploy <service> --project <project> --region <region> --image <digest> \
     --service-account <runtime-sa> --add-cloudsql-instances <project>:<region>:<instance> \
     --set-secrets PHALANX_POSTGRES_DSN=<dsn-secret>:latest,PHALANX_OWNER_TOKEN=<owner-secret>:latest,PHALANX_RUNNER_TOKEN=<runner-secret>:latest \
     --no-cpu-throttling --min-instances 1 --max-instances <budgeted> --allow-unauthenticated
   ```

   Phalanx bearer auth protects the API, and the pipeline expects anonymous `/health` and a
   401 for owner status, so the service must allow unauthenticated invocation. Settle every
   setting now: later pipeline deploys refuse any change except
   [declared Google sign-in](google-sign-in.md#deploy-pipeline-settings) and audit epoch
   advancement if [external maintenance](cloud-run-maintenance-rollout.md) is already active.
8. **Check the precondition.** `gcloud run services describe <service>` must show one
   revision with all traffic, and its image must answer `--version` with a commit on `main`
   whose PostgreSQL schema matches the initialized database. The workflow's *Identify the
   serving revision and its commit* and *Plan the deployment* steps refuse anything else.
9. **Enable the pipeline.** Set `PHALANX_DEPLOY_PAUSED` to `true`, then the
   [repository variables](deployment.md#automatic-cloud-run-deployment). Unset the pause
   when the first deploy is wanted; the next CI-green `main` push then deploys.

## Custom domain

A Cloud Run domain mapping serves the service on your own subdomain with a Google-managed
certificate; the `run.app` URL keeps working. The pipeline does not manage the mapping.
Once per domain, as a verified owner of the parent domain (`gcloud domains verify <domain>`):

1. `gcloud beta run domain-mappings create --service <service> --domain <host> --region <region> --project <project>`.
2. At your DNS provider add the CNAME record it prints for `<host>` (`ghs.googlehosted.com.`).
   `gcloud beta run domain-mappings describe --domain <host> --region <region>` reports
   `Ready` once DNS resolves and the certificate is issued, usually within an hour.
3. With Google sign-in, add `https://<host>/operator/auth/google/callback` as an authorized
   redirect URI on the OAuth client, then set `PHALANX_DEPLOY_GOOGLE_REDIRECT_URL` to it;
   the next deploy applies it. Browser sign-in started on another host, such as `run.app`,
   then moves to `<host>`; bearer clients may use either URL.
