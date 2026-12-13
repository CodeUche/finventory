#!/usr/bin/env bash
#
# Deploy a backend build to AWS.
#
# Deploys are deliberately manual. CI builds and pushes an image to ECR and
# stops there: the GitHub OIDC role has ECR rights and nothing else, so a
# compromised workflow cannot roll production (see infra/terraform/github_oidc.tf).
# This script runs on YOUR credentials instead, and is the supported way to ship.
#
# Usage:
#   ./infra/deploy.sh                 # deploy the image built from origin/main
#   ./infra/deploy.sh <git-sha>       # deploy a specific image tag
#   DRY_RUN=1 ./infra/deploy.sh       # show what would happen, change nothing
#
# What it does, in order:
#   1. Resolves the image tag and checks that image actually exists in ECR
#   2. Reads the secrets every terraform apply has to be handed back
#   3. Points the migrate task definition at THE IMAGE BEING DEPLOYED
#   4. Runs migrations ONCE as a standalone task and waits for it to succeed
#      (never per-container — see the concurrent-migrate race in ecs.tf)
#   5. Rolls the three services onto the new image via terraform apply
#   6. Waits for the rollout, re-checks what is live, and checks health
#
# Migrations gate the rollout: if step 4 fails, nothing is deployed.

set -euo pipefail

REGION="${AWS_REGION:-eu-west-1}"
CLUSTER="audity-cluster"
REPO="audity-backend"
HEALTH_URL="https://api.auditytechnologies.com/api/v1/health/"
TF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/terraform" && pwd)"
DRY_RUN="${DRY_RUN:-0}"

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
fail() { printf '\n\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

# ── 1. Resolve and verify the image ──────────────────────────────────────────
TAG="${1:-}"
if [ -z "$TAG" ]; then
  TAG="$(git rev-parse origin/main)"
  say "No tag given — using origin/main: ${TAG:0:12}"
fi

say "Checking the image exists in ECR"
aws ecr describe-images --repository-name "$REPO" --image-ids "imageTag=$TAG" \
  --region "$REGION" --query 'imageDetails[0].imagePushedAt' --output text \
  || fail "No image tagged $TAG in ECR. CI pushes one per commit to main — has that build finished?"

CURRENT="$(aws ecs describe-task-definition --task-definition audity-api --region "$REGION" \
  --query 'taskDefinition.containerDefinitions[0].image' --output text | cut -d: -f2)"
say "Currently deployed: ${CURRENT:0:12}    Deploying: ${TAG:0:12}"
[ "$CURRENT" = "$TAG" ] && say "That image is already live. Continuing anyway (this re-runs migrations)."

if [ "$DRY_RUN" = "1" ]; then say "DRY_RUN=1 — stopping here, nothing changed."; exit 0; fi

# ── 2. Secrets every terraform apply has to be handed back ───────────────────
# Every var-backed secret must be re-supplied on EVERY apply, not just the one
# the image needs. local.static_secrets_with_value in secrets.tf decides
# membership from the CURRENT var value, so a var left empty drops its key out
# of the for_each and Terraform plans to DESTROY the live secret version.
# prevent_destroy then aborts the whole apply. Not hypothetical: seven
# third-party credentials were added on 2026-09-10 and the next deploy would
# have died on exactly this.
#
# So read each one back out of Secrets Manager and forward it as a TF_VAR.
# Anything genuinely unset stays unset, which is correct - it was never in the
# for_each to begin with.
#
# APP_DATABASE_URL is deliberately EXCLUDED: its version was removed from
# Terraform state on 2026-09-06 so that a forgotten var could never destroy the
# database credentials. Re-supplying it here would quietly pull it back under
# Terraform management and undo that. Rotate it with put-secret-value instead.
SECRET_VARS="field_encryption_key brevo_api_key sentry_dsn paystack_secret_key paystack_public_key
flutterwave_secret_key nango_secret_key nango_webhook_secret telegram_bot_token
telegram_webhook_secret groq_api_key posthog_api_key digitax_app_api_key
digitax_webhook_secret"

for name in $SECRET_VARS; do
  val="$(aws secretsmanager get-secret-value --secret-id "audity/$name" \
          --region "$REGION" --query SecretString --output text 2>/dev/null || true)"
  if [ -n "$val" ] && [ "$val" != "None" ]; then
    export "TF_VAR_$name=$val"
    echo "  forwarding $name (${#val} chars)"
  fi
done

[ -n "${TF_VAR_field_encryption_key:-}" ] || fail "audity/field_encryption_key has no value - cannot apply."

# ── 3. Point the migrate task definition at the image being deployed ─────────
# THIS STEP IS THE WHOLE POINT OF THE ORDERING. The migrate task definition is
# Terraform-managed and keeps whatever image the LAST deploy left on it, so
# without this the migration step below runs the PREVIOUS release's code — which
# of course reports "No migrations to apply", exits 0, and sails through the
# gate below while the new release's migrations are never applied.
#
# That is not a theoretical failure. On 2026-09-11 release 1576db6c deployed
# exactly that way: migrations "succeeded" against 23bbaf68 at 16:41, the
# services rolled onto the new image at 17:01, and production spent six days
# throwing 500s (purchases.billed_before_receipt / budgets.period_id do not
# exist) on the purchase orders, bills and budgets pages. Seven migrations were
# silently skipped. The old image can NEVER detect this — it always has nothing
# to apply — so the exit-code gate in step 4 is worthless on its own.
#
# -target is deliberate and matches the manual runbook in terraform/README.md:
# a plain apply here would also roll api/worker/beat onto the new image against
# an unmigrated database, which is the failure we are ordering around.
say "Pointing the migrate task definition at ${TAG:0:12}"
( cd "$TF_DIR" && TF_VAR_image_tag="$TAG" terraform apply -input=false -auto-approve \
    -target=aws_ecs_task_definition.migrate )

MIGRATE_IMAGE="$(aws ecs describe-task-definition --task-definition audity-migrate --region "$REGION" \
  --query 'taskDefinition.containerDefinitions[0].image' --output text | cut -d: -f2)"
[ "$MIGRATE_IMAGE" = "$TAG" ] || fail "The migrate task definition is on ${MIGRATE_IMAGE:0:12}, not ${TAG:0:12}.
Migrating with the wrong image is how the 2026-09-11 silent-skip happened, so this stops here.
Nothing has been deployed."
say "Migrate task definition confirmed on ${TAG:0:12}"

# ── 4. Migrations, once, as a standalone task ────────────────────────────────
say "Running migrations as a one-off task"
SUBNETS="$(cd "$TF_DIR" && terraform output -json private_app_subnet_ids | tr -d '[]"\n ' )"
SG="$(cd "$TF_DIR" && terraform output -raw ecs_tasks_security_group_id)"

TASK_ARN="$(aws ecs run-task \
  --cluster "$CLUSTER" \
  --task-definition audity-migrate \
  --launch-type FARGATE \
  --region "$REGION" \
  --network-configuration "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SG],assignPublicIp=DISABLED}" \
  --query 'tasks[0].taskArn' --output text)"
[ -n "$TASK_ARN" ] && [ "$TASK_ARN" != "None" ] || fail "Could not start the migrate task."
echo "  task: ${TASK_ARN##*/}"

echo "  waiting for migrations to finish..."
aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$TASK_ARN" --region "$REGION"

EXIT_CODE="$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$TASK_ARN" --region "$REGION" \
  --query 'tasks[0].containers[0].exitCode' --output text)"
if [ "$EXIT_CODE" != "0" ]; then
  echo "  migrate task exited $EXIT_CODE — logs:"
  aws logs tail "/ecs/audity/migrate" --since 10m --region "$REGION" 2>/dev/null | tail -40 || true
  fail "Migrations failed. NOTHING has been deployed — the running services are untouched."
fi
say "Migrations succeeded"

# ── 5. Roll the services ─────────────────────────────────────────────────────
say "Rolling services onto ${TAG:0:12}"
# NOTE: on the Windows dev machine, Avast's TLS interception breaks terraform's
# plugin handshake — run terraform through Docker there. See project memory.
( cd "$TF_DIR" && TF_VAR_image_tag="$TAG" terraform apply -input=false -auto-approve )

# ── 6. Verify ────────────────────────────────────────────────────────────────
say "Waiting for the rollout to settle"
aws ecs wait services-stable --cluster "$CLUSTER" \
  --services audity-api audity-worker audity-beat --region "$REGION"

# The apply above is the one place a forgotten/empty -var can quietly put a
# different image on a service (see var.image_tag's header comment in ecs.tf —
# a stale default once reverted production code). Migrations have already run
# for $TAG at this point, so a service left on anything else is the same
# code/database mismatch this script exists to prevent. Say so loudly.
say "Confirming what is actually live"
for svc in api worker beat; do
  LIVE="$(aws ecs describe-task-definition --task-definition "audity-$svc" --region "$REGION" \
    --query 'taskDefinition.containerDefinitions[0].image' --output text | cut -d: -f2)"
  if [ "$LIVE" = "$TAG" ]; then
    echo "  audity-$svc: ${LIVE:0:12} ok"
  else
    fail "audity-$svc is on ${LIVE:0:12}, but migrations ran for ${TAG:0:12}.
The database and that service are now out of step — the exact 2026-09-11 failure mode.
Re-run this script, or check that the apply above got -var image_tag=$TAG."
  fi
done

say "Health check"
# curl reports 000 for "never got a reply", which covers a genuinely dead
# service AND a local TLS problem. On a workstation running TLS-inspecting
# antivirus, curl's certificate-revocation check fails against the intercepted
# chain and returns 000 for an endpoint that is perfectly healthy — this script
# reported exactly that false failure on 2026-09-24 after a deploy that had in
# fact succeeded, which is worse than no check: it teaches you to ignore it.
#
# So on 000 specifically, retry once with revocation checking disabled. If THAT
# succeeds the service is up and the local machine was the problem; say so
# rather than passing silently, because the operator should know their check is
# degraded. Any other status is a real answer from a real server and is
# reported as-is.
health_probe() {
  local extra="${1:-}" code
  # On failure curl has already printed its own 000 for -w, so the fallback must
  # replace that output, not add to it ("HTTP 200000" / "000000").
  # shellcheck disable=SC2086
  if code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 $extra "$HEALTH_URL" 2>/dev/null)"; then
    echo "$code"
  else
    echo 000
  fi
}

for i in 1 2 3 4 5; do
  STATUS="$(health_probe)"
  if [ "$STATUS" = "000" ]; then
    RELAXED="$(health_probe --ssl-no-revoke)"
    if [ "$RELAXED" = "200" ]; then
      echo "  attempt $i/5: HTTP 200 (only with --ssl-no-revoke)"
      say "Deployed ${TAG:0:12} successfully"
      echo "  NOTE: the plain probe could not complete a TLS handshake from THIS machine"
      echo "  (TLS-inspecting antivirus breaks curl's revocation check). The service is"
      echo "  healthy; your local health check is the degraded part."
      exit 0
    fi
    STATUS="$RELAXED"
  fi
  echo "  attempt $i/5: HTTP $STATUS"
  if [ "$STATUS" = "200" ]; then
    say "Deployed ${TAG:0:12} successfully"
    exit 0
  fi
  sleep 10
done

fail "Services rolled but the health endpoint is not returning 200. Check:
  aws ecs describe-services --cluster $CLUSTER --services audity-api --region $REGION
  aws logs tail /ecs/audity/api --since 10m --region $REGION"
