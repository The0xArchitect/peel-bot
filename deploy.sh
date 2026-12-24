#!/bin/bash
# Deploy the bot to Cloud Run. Safe to run again: it creates what's missing and updates the rest.
#
#   ./deploy.sh
#
# Reads PEEL_BOT_TOKEN, DATABASE_URL, DATABASE_URL_UNPOOLED, ADMIN_USER_ID and PUBLISHER from .env.
# Needs gcloud (logged in) and uv. Set PROJECT or REGION to deploy elsewhere.
set -euo pipefail
cd "$(dirname "$0")"

PROJECT=${PROJECT:-alice-bikeshop}
REGION=${REGION:-us-central1} # near the database, and in Cloud Run's free tier
INPUTS=(peel_bot Dockerfile pyproject.toml uv.lock)
IMAGE=$REGION-docker.pkg.dev/$PROJECT/peel/bot:$(git log -1 --format=%h -- "${INPUTS[@]}")
ACCOUNT=peel-bot@$PROJECT.iam.gserviceaccount.com
QUEUE=projects/$PROJECT/locations/$REGION/queues/peel-jobs
export CLOUDSDK_CORE_PROJECT=$PROJECT CLOUDSDK_CORE_DISABLE_PROMPTS=1

step() { printf '\n== %s\n' "$1"; }
setting() { sed -n "s/^$1=//p" .env | tail -1 | sed -E "s/^[\"']|[\"']\$//g"; }

if [ -n "$(git status --porcelain -- "${INPUTS[@]}")" ]; then
    echo "Commit your changes first: images are named after the commit they contain." >&2
    exit 1
fi

# From .env only, even if the shell exports something by the same name for another project.
for name in PEEL_BOT_TOKEN DATABASE_URL DATABASE_URL_UNPOOLED ADMIN_USER_ID PUBLISHER; do
    export "$name=$(setting $name)"
done
: "${PEEL_BOT_TOKEN:?is missing from .env}" "${DATABASE_URL:?is missing from .env}" "${DATABASE_URL_UNPOOLED:?is missing from .env}"

step "Services"
gcloud services enable run.googleapis.com cloudtasks.googleapis.com secretmanager.googleapis.com \
    artifactregistry.googleapis.com cloudbuild.googleapis.com

step "Service account"
gcloud iam service-accounts describe "$ACCOUNT" >/dev/null 2>&1 ||
    gcloud iam service-accounts create peel-bot --display-name "Peel bot"

step "Secrets"
save_secret() {
    gcloud secrets describe "$1" >/dev/null 2>&1 || gcloud secrets create "$1" --replication-policy automatic
    if [ "$(gcloud secrets versions access latest --secret "$1" 2>/dev/null)" != "$2" ]; then
        printf %s "$2" | gcloud secrets versions add "$1" --data-file=-
    fi
    for attempt in 1 2 3 4 5; do # a new service account takes a moment to be known everywhere
        gcloud secrets add-iam-policy-binding "$1" --member "serviceAccount:$ACCOUNT" \
            --role roles/secretmanager.secretAccessor >/dev/null && return
        sleep 5
    done
    return 1
}
save_secret peel-bot-token "$PEEL_BOT_TOKEN"
save_secret peel-database-url "$DATABASE_URL"

step "Image"
gcloud artifacts repositories describe peel --location "$REGION" >/dev/null 2>&1 ||
    gcloud artifacts repositories create peel --location "$REGION" --repository-format docker
# One image is about 280 MB and the first 500 MB are free. Cloud Run keeps its own copy of what it runs.
gcloud artifacts repositories set-cleanup-policies peel --location "$REGION" --no-dry-run --policy /dev/stdin >/dev/null <<'JSON'
[{"name": "drop-old", "action": {"type": "Delete"}, "condition": {"tagState": "any", "olderThan": "1d"}},
 {"name": "keep-latest", "action": {"type": "Keep"}, "mostRecentVersions": {"keepCount": 1}}]
JSON
gcloud artifacts docker images describe "$IMAGE" >/dev/null 2>&1 ||
    gcloud builds submit --region "$REGION" --tag "$IMAGE" --quiet --suppress-logs

step "Database"
uv run --quiet python -m peel_bot.migrate

SECRETS=PEEL_BOT_TOKEN=peel-bot-token:latest,DATABASE_URL=peel-database-url:latest

step "Worker"
gcloud run deploy peel-worker --image "$IMAGE" --region "$REGION" --service-account "$ACCOUNT" --args worker \
    --no-allow-unauthenticated --cpu 4 --memory 4Gi --concurrency 1 --timeout 1800 \
    --min-instances 0 --max-instances 2 --cpu-boost --cpu-throttling \
    --set-secrets "$SECRETS" --set-env-vars "PUBLISHER=${PUBLISHER:-Peel}" --quiet
WORKER_URL=$(gcloud run services describe peel-worker --region "$REGION" --format 'value(status.url)')
gcloud run services add-iam-policy-binding peel-worker --region "$REGION" \
    --member "serviceAccount:$ACCOUNT" --role roles/run.invoker >/dev/null

step "Queue"
VERB=update
gcloud tasks queues describe peel-jobs --location "$REGION" >/dev/null 2>&1 || VERB=create
gcloud tasks queues $VERB peel-jobs --location "$REGION" --max-concurrent-dispatches 2 \
    --max-attempts 10 --min-backoff 30s --max-backoff 300s
gcloud tasks queues add-iam-policy-binding peel-jobs --location "$REGION" \
    --member "serviceAccount:$ACCOUNT" --role roles/cloudtasks.enqueuer >/dev/null
# Lets the bot create tasks that call the worker under this same identity.
gcloud iam service-accounts add-iam-policy-binding "$ACCOUNT" \
    --member "serviceAccount:$ACCOUNT" --role roles/iam.serviceAccountUser >/dev/null

step "Bot"
gcloud run deploy peel-bot --image "$IMAGE" --region "$REGION" --service-account "$ACCOUNT" --args web \
    --allow-unauthenticated --cpu 1 --memory 512Mi --concurrency 20 --timeout 60 \
    --min-instances 0 --max-instances 2 --cpu-boost --cpu-throttling \
    --set-secrets "$SECRETS" \
    --set-env-vars "PUBLISHER=${PUBLISHER:-Peel},WORKER_URL=$WORKER_URL,TASKS_QUEUE=$QUEUE,TASKS_SERVICE_ACCOUNT=$ACCOUNT" --quiet
BOT_URL=$(gcloud run services describe peel-bot --region "$REGION" --format 'value(status.url)')

step "Webhook"
uv run --quiet peel-bot register "$BOT_URL"
