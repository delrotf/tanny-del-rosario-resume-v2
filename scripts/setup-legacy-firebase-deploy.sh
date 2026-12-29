#!/usr/bin/env bash
# One-time keyless GitHub Actions setup. Run in the owner's Google Cloud Shell.
set -euo pipefail
export CLOUDSDK_CORE_DISABLE_PROMPTS=1

owner_id=25953312
location=global
provider=github-master
workflow=.github/workflows/firebase-hosting.yml

verify_project() {
  local project="$1" number="$2" actual
  actual="$(gcloud projects describe "$project" --format='value(projectNumber)')"
  if [[ "$actual" != "$number" ]]; then
    printf 'Unexpected project number for %s: %s (expected %s). Stopping.\n' "$project" "$actual" "$number" >&2
    exit 1
  fi
}

# New service accounts can take 60 seconds or more to become visible across
# Google Cloud IAM. Retry only the documented not-found propagation errors;
# fail closed on permission, configuration, quota, or other errors.
retry_account() {
  local attempt=1 delay=5 output errors status
  errors="$(mktemp)"
  while true; do
    if output="$("$@" 2>"$errors")"; then
      cat "$errors" >&2
      rm -f "$errors"
      printf '%s' "$output"
      return 0
    else
      status=$?
    fi
    if (( attempt >= 7 )) || ! grep -Eiq 'NOT_FOUND|service account.*does not exist|service account.*not found' "$errors"; then
      cat "$errors" >&2
      rm -f "$errors"
      return "$status"
    fi
    printf 'Waiting %s seconds for service-account propagation (attempt %s/7).\n' "$delay" "$attempt" >&2
    sleep "$delay"
    ((attempt+=1))
    delay=$(( delay < 30 ? delay*2 : 60 ))
  done
}

# Verify both destinations before changing IAM.
verify_project tanny-del-rosario-resume 69897593897
verify_project test-bfbbe 972529722845

setup() {
  local version="$1" project="$2" number="$3" repo="$4" repo_id="$5"
  local pool="resume-${version}-github-deploy" account="resume-${version}-hosting-deploy"
  local email="${account}@${project}.iam.gserviceaccount.com"
  local title="Resume ${version^^} GitHub Hosting"
  local mapping='google.subject=assertion.sub,attribute.repository_id=assertion.repository_id,attribute.repository_owner_id=assertion.repository_owner_id,attribute.ref=assertion.ref,attribute.workflow_ref=assertion.workflow_ref'
  local condition="assertion.repository_owner_id == '$owner_id' && assertion.repository_id == '$repo_id' && assertion.ref == 'refs/heads/master' && assertion.workflow_ref == '$repo/$workflow@refs/heads/master' && (assertion.event_name == 'push' || assertion.event_name == 'workflow_dispatch')"
  echo "Configuring $version: $repo master → $project"
  gcloud services enable iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com cloudresourcemanager.googleapis.com firebasehosting.googleapis.com --project="$project"
  # Dedicated identities only: do not alter an unrelated existing resource.
  local pools
  pools="$(gcloud iam workload-identity-pools list --project="$project" --location="$location" --format='value(name)')"
  if ! grep -Fxq "projects/$number/locations/$location/workloadIdentityPools/$pool" <<< "$pools"; then
    gcloud iam workload-identity-pools create "$pool" --project="$project" --location="$location" --display-name="$title"
  else
    [[ "$(gcloud iam workload-identity-pools describe "$pool" --project="$project" --location="$location" --format='value(displayName)')" == "$title" ]] || { echo 'Unexpected pool; stopping.' >&2; exit 1; }
  fi

  local providers
  providers="$(gcloud iam workload-identity-pools providers list --project="$project" --location="$location" --workload-identity-pool="$pool" --format='value(name)')"
  local expected_provider="projects/$number/locations/$location/workloadIdentityPools/$pool/providers/$provider"
  if [[ -z "$providers" ]]; then
    gcloud iam workload-identity-pools providers create-oidc "$provider" --project="$project" --location="$location" --workload-identity-pool="$pool" --display-name="$title" --issuer-uri=https://token.actions.githubusercontent.com --attribute-mapping="$mapping" --attribute-condition="$condition"
  elif [[ "$providers" != "$expected_provider" ]]; then
    echo 'Unexpected provider(s) in dedicated pool; stopping.' >&2; exit 1
  fi
  gcloud iam workload-identity-pools providers describe "$provider" --project="$project" --location="$location" --workload-identity-pool="$pool" --format=json |
    python3 -c 'import json,sys; p=json.load(sys.stdin); expected=dict(v.split("=",1) for v in sys.argv[1].split(",")); assert p.get("attributeMapping")==expected and p.get("attributeCondition")==sys.argv[2] and p.get("oidc",{}).get("issuerUri")=="https://token.actions.githubusercontent.com" and not p.get("disabled",False) and p.get("state")=="ACTIVE", "Unexpected provider settings; stopping."' "$mapping" "$condition"

  local accounts
  accounts="$(gcloud iam service-accounts list --project="$project" --format='value(email)')"
  if ! grep -Fxq "$email" <<< "$accounts"; then
    gcloud iam service-accounts create "$account" --project="$project" --display-name="$title" --description="$title"
  fi

  # Always verify the service account is visible, dedicated, enabled and keyless
  # before granting anything. On reruns the account is reused, not recreated.
  local service_account keys
  service_account="$(retry_account gcloud iam service-accounts describe "$email" --project="$project" --format=json)"
  python3 -c 'import json,sys; a=json.load(sys.stdin); assert a.get("email")==sys.argv[1] and a.get("displayName")==sys.argv[2] and a.get("description")==sys.argv[2] and not a.get("disabled",False), "Unexpected service account; stopping."' "$email" "$title" <<< "$service_account"
  keys="$(retry_account gcloud iam service-accounts keys list --iam-account="$email" --project="$project" --managed-by=user --format='value(name)')"
  [[ -z "$keys" ]] || { echo 'Unexpected user-managed key; stopping.' >&2; exit 1; }

  retry_account gcloud projects add-iam-policy-binding "$project" --member="serviceAccount:$email" --role=roles/firebasehosting.admin --condition=None --quiet --format=none
  retry_account gcloud iam service-accounts add-iam-policy-binding "$email" --project="$project" --member="principalSet://iam.googleapis.com/projects/$number/locations/global/workloadIdentityPools/$pool/attribute.repository_id/$repo_id" --role=roles/iam.workloadIdentityUser --condition=None --quiet --format=none
  echo "Configured $version: $email"
}

echo 'Creates two dedicated keyless deployment identities only. No keys, billing, database changes or Hosting release.'
echo 'Firebase Hosting Admin covers Hosting resources within each respective project.'
setup v1 tanny-del-rosario-resume 69897593897 delrotf/tanny-del-rosario-resume 112346432
setup v2 test-bfbbe 972529722845 delrotf/tanny-del-rosario-resume-v2 194760172
echo 'SUCCESS: both keyless identities configured. Allow a few minutes for IAM propagation.'
