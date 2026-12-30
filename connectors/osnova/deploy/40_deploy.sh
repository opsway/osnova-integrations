#!/usr/bin/env bash
# Build and deploy the connector to Cloud Run: private (no unauthenticated calls), its token from
# Secret Manager, the push identity and audience it checks. Pub/Sub's pushes carry an OIDC token
# Cloud Run checks at the edge, and the service checks again (src/osnova_connector/app.py).
# CONNECTOR=<name> deploys a second deployment, for another OSNOVA instance (env.sh): its own
# service, identities and token, the people it lists (MAILBOXES) and its streams (STREAMS).

source "$(dirname "$0")/env.sh"
require_gcloud
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

c_step "$DEPLOYMENT: artifact registry"
if gcloud artifacts repositories describe "$REPO_NAME" --location="$REGION" --project="$PROJECT" >/dev/null 2>&1; then
  c_ok "repo $REPO_NAME exists"
else
  gcloud artifacts repositories create "$REPO_NAME" --repository-format=docker --location="$REGION" --project="$PROJECT"
  c_ok "created repo $REPO_NAME"
fi

c_step "build image via Cloud Build"
gcloud builds submit "$ROOT" --tag="${IMAGE}:latest" --project="$PROJECT" --region="$REGION" --suppress-logs 2>&1 | tail -3
c_ok "image pushed: ${IMAGE}:latest"

c_step "deploy Cloud Run service"
# The deployment's token, and each support client's from its own secret: a
# secret with no version fails the deploy, so 20_secret.sh's versions come first.
secrets="MIND_TOKEN=${TOKEN_SECRET}:latest"
while read -r _ secret variable; do
  secrets+=",${variable}=${secret}:latest"
done < <(support_clients)
# The audience is the service's own URL; on a first deploy it isn't known yet, so a second
# deploy sets it (the script runs twice then, harmlessly).
url="$(service_url 2>/dev/null || true)"
gcloud run deploy "$SERVICE_NAME" \
  --image="${IMAGE}:latest" --project="$PROJECT" --region="$REGION" \
  --service-account="$RUNNER_SA_EMAIL" --no-allow-unauthenticated --ingress=all \
  --min-instances=0 --max-instances=5 --concurrency=8 --cpu=1 --memory=512Mi --timeout=120 \
  --set-secrets="$secrets" \
  --set-env-vars="MIND_URL=${MIND_URL},INSTANCE=${INSTANCE}" \
  --set-env-vars="PUSH_SERVICE_ACCOUNT=${PUSH_SA_EMAIL},PUSH_AUDIENCE=${url:-unset}" \
  --set-env-vars="JIRA_SITE=${JIRA_SITE}" --set-env-vars="^|^ORG_DOMAINS=${ORG_DOMAINS}" \
  --set-env-vars="COMMENTING_APP=${COMMENTING_APP}" \
  --set-env-vars="^|^GREEN_WORKFLOWS=${GREEN_WORKFLOWS}" \
  --set-env-vars="ORC_SUPERSEDED_TOKENS=${ORC_SUPERSEDED_TOKENS}" \
  --set-env-vars="^|^ORC_TASK_CLIENTS=${ORC_TASK_CLIENTS}" \
  --set-env-vars="ORC_TASK_IMPORTANCE=${ORC_TASK_IMPORTANCE}" \
  --set-env-vars="^|^SUPPORT_INSTANCES=${SUPPORT_INSTANCES}" --set-env-vars="SUPPORT_PROJECT=${SUPPORT_PROJECT}" \
  --set-env-vars="^|^MAILBOXES=${MAILBOXES}" --set-env-vars="^|^STREAMS=${STREAMS}" \
  --quiet
url="$(service_url)"
c_ok "deployed: $url"

c_step "the push identity may invoke it"
gcloud run services add-iam-policy-binding "$SERVICE_NAME" --project="$PROJECT" --region="$REGION" \
  --member="serviceAccount:${PUSH_SA_EMAIL}" --role="roles/run.invoker" >/dev/null
c_ok "$PUSH_SA → run.invoker"
echo "  next: ${CONNECTOR:+CONNECTOR=$CONNECTOR }./deploy/50_subscriptions.sh"
