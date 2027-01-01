#!/usr/bin/env bash
# Idempotent GitHub repository bootstrap script for contribute.sh system repositories.
#
# Provisions the 6-primitive Arbiter + Sealed Check-Runner security controls:
#   (a) Dec 2, 2026 path-scoped `pull_request_target` Actions policy
#       (`POST /repos/{owner}/{repo}/actions/policies`, `X-GitHub-Api-Version: 2026-03-10`)
#       strictly for `.github/workflows/scope.yml` (never repo-wide).
#   (b) Orphan `ledger` branch (`ledger.ndjson`, `state.json`, `baselines/.gitkeep`, `trials.json`).
#   (c) GitHub Private Vulnerability Reporting (`PUT .../private-vulnerability-reporting`).
#   (d) Merge-commits-only repository settings + protected `production-release` environment.
#   (e) Repository Ruleset on `main` restricting pushes/merges exclusively to the Arbiter GitHub App
#       and requiring `arbiter/ready` (+ 5 non-skipping checks), with automatic Classic Branch
#       Protection fallback, plus force-push/deletion protection on `ledger`.
#
# Usage:
#   ./tools/bootstrap-repo.sh --repo OWNER/SYSTEM [--phase init|protect|all] \
#       [--arbiter-app-id <APP_ID>] [--stop-holder-id <USER_ID>] [--deputy-id <USER_ID>]

set -euo pipefail

REPO=""
PHASE="all"
ARBITER_APP_ID=""
STOP_HOLDER_ID=""
DEPUTY_ID="0"
LEDGER_MODE="public_minimal"
CLOSED_TEST_MACHINE_ID="0"

usage() {
  cat <<'EOF'
Usage: tools/bootstrap-repo.sh --repo <owner/repo> [options]

Options:
  --repo <owner/repo>                  Target GitHub repository (required)
  --phase <init|protect|all>           Bootstrap phase:
                                         init    = (a) Dec 2, 2026 scope.yml PRT policy
                                                   (b) orphan ledger branch
                                                   (c) Private Vulnerability Reporting
                                                   (d) merge-commits-only + production-release env
                                         protect = (e) main Ruleset (Arbiter App exclusive + arbiter/ready)
                                                   with Classic Branch Protection fallback, plus ledger lock
                                         all     = init + protect (default)
  --arbiter-app-id <int64>               Numeric GitHub App ID for the Arbiter integration
  --stop-holder-id <int64>             Numeric GitHub user ID of Emergency Stop Holder
  --steward-id <int64>                 Alias for --stop-holder-id
  --deputy-id <int64>                  Numeric GitHub user ID of Deputy (default: 0)
  --mode <public_minimal|closed_test>  Initial ledger mode (default: public_minimal)
  --closed-test-machine-id <int64>     Required numeric GitHub ID of shared machine account when --mode closed_test
  -h, --help                           Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --phase) PHASE="$2"; shift 2 ;;
    --arbiter-app-id|--clerk-app-id) ARBITER_APP_ID="$2"; shift 2 ;;
    --stop-holder-id|--steward-id) STOP_HOLDER_ID="$2"; shift 2 ;;
    --deputy-id) DEPUTY_ID="$2"; shift 2 ;;
    --mode) LEDGER_MODE="$2"; shift 2 ;;
    --closed-test-machine-id) CLOSED_TEST_MACHINE_ID="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 2 ;;
  esac
done

if [[ -z "$REPO" || "$REPO" != */* ]]; then
  echo "ERROR: --repo <owner/repo> is required" >&2
  exit 2
fi

if [[ "$PHASE" != "init" && "$PHASE" != "protect" && "$PHASE" != "all" ]]; then
  echo "ERROR: --phase must be one of init|protect|all (got $PHASE)" >&2
  exit 2
fi

if [[ "$LEDGER_MODE" != "public_minimal" && "$LEDGER_MODE" != "closed_test" ]]; then
  echo "ERROR: --mode must be public_minimal or closed_test (got $LEDGER_MODE)" >&2
  exit 2
fi

if [[ "$LEDGER_MODE" == "closed_test" && ( ! "$CLOSED_TEST_MACHINE_ID" =~ ^[0-9]+$ || "$CLOSED_TEST_MACHINE_ID" -le 0 ) ]]; then
  echo "ERROR: --mode closed_test requires a positive numeric --closed-test-machine-id to prevent public [virtual_actor] spoofing" >&2
  exit 2
fi

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || { echo "ERROR: required command '$1' not found" >&2; exit 1; }
}

require_cmd gh
require_cmd git
require_cmd jq

provision_prt_policy() {
  echo "[bootstrap:a] Provisioning Dec 2, 2026 path-scoped pull_request_target policy (strictly .github/workflows/scope.yml)..."
  local policy_name="Allow pull_request_target for trusted scope.yml only"
  local existing_id=""
  existing_id="$(gh api -H "X-GitHub-Api-Version: 2026-03-10" "repos/${REPO}/actions/policies" 2>/dev/null \
    | jq -r --arg name "$policy_name" '(if type == "object" then .policies else . end)[]? | select(.name == $name) | .id' | head -n1 || true)"

  if [[ -n "$existing_id" ]]; then
    echo "[bootstrap:a] Policy already present (id=${existing_id}); skipping duplicate creation."
    return 0
  fi

  local payload
  payload="$(cat <<'JSON'
{
  "name": "Allow pull_request_target for trusted scope.yml only",
  "target": "actions",
  "enforcement": "active",
  "conditions": {
    "workflow_path": {
      "include": [".github/workflows/scope.yml"],
      "exclude": []
    }
  },
  "rules": [
    {
      "type": "restrict_action_events",
      "parameters": {
        "allowed_events": ["pull_request_target"]
      }
    }
  ]
}
JSON
)"

  local created
  created="$(printf '%s' "$payload" | gh api -X POST \
    -H "Accept: application/vnd.github+json" \
    -H "X-GitHub-Api-Version: 2026-03-10" \
    "repos/${REPO}/actions/policies" --input -)"
  local created_id
  created_id="$(printf '%s' "$created" | jq -r '.id')"
  echo "[bootstrap:a] Created path-scoped Actions policy id=${created_id} for .github/workflows/scope.yml."
}

init_orphan_ledger_branch() {
  echo "[bootstrap:b] Ensuring orphan 'ledger' branch exists on ${REPO}..."
  if gh api "repos/${REPO}/branches/ledger" >/dev/null 2>&1; then
    echo "[bootstrap:b] Orphan 'ledger' branch already exists; preserving append-only history."
    return 0
  fi

  local repo_id
  repo_id="$(gh api "repos/${REPO}" --jq '.id')"
  if [[ -z "$STOP_HOLDER_ID" ]]; then
    STOP_HOLDER_ID="$(gh api user --jq '.id')"
  fi

  local tmp_dir
  tmp_dir="$(mktemp -d)"
  trap 'rm -rf "$tmp_dir"' RETURN

  local now_iso
  now_iso="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  local clone_dir="${tmp_dir}/work"
  git clone --no-checkout "https://github.com/${REPO}.git" "$clone_dir"
  git -C "$clone_dir" checkout --orphan ledger
  git -C "$clone_dir" rm -rf . >/dev/null 2>&1 || true

  mkdir -p "${clone_dir}/baselines"
  : > "${clone_dir}/baselines/.gitkeep"
  printf '{"trials": []}\n' > "${clone_dir}/trials.json"

  jq -cn \
    --arg ts "$now_iso" \
    --arg repo "$REPO" \
    --arg mode "$LEDGER_MODE" \
    --argjson repo_id "$repo_id" \
    --argjson stop_holder "$STOP_HOLDER_ID" \
    --argjson deputy "$DEPUTY_ID" \
    --argjson machine_id "$CLOSED_TEST_MACHINE_ID" \
    '{comment_id: 1, created_at: $ts, type: "init_system", system_repo: $repo, github_repo_id: $repo_id, mode: $mode, stop_holder_owner_id: $stop_holder, deputy_owner_id: $deputy, team_owner_ids: ([$stop_holder, $deputy] | map(select(. > 0)) | unique)} + (if $machine_id > 0 then {closed_test_machine_account_id: $machine_id} else {} end)' \
    > "${clone_dir}/ledger.ndjson"

  printf '[]\n' > "${tmp_dir}/empty_events.json"
  if command -v arbiter >/dev/null 2>&1; then
    arbiter reduce \
      --ledger "${clone_dir}/ledger.ndjson" \
      --events "${tmp_dir}/empty_events.json" \
      --out-ledger "${clone_dir}/ledger.ndjson" \
      --out-state "${clone_dir}/state.json"
  else
    jq -cn \
      --arg repo "$REPO" \
      --arg mode "$LEDGER_MODE" \
      --argjson repo_id "$repo_id" \
      --argjson stop_holder "$STOP_HOLDER_ID" \
      --argjson deputy "$DEPUTY_ID" \
      --argjson machine_id "$CLOSED_TEST_MACHINE_ID" \
      '{meta: ({schema_version: "2.0.0", system_repo: $repo, github_repo_id: $repo_id, mode: $mode, stop_holder_owner_id: $stop_holder, deputy_owner_id: $deputy, team_owner_ids: ([$stop_holder, $deputy] | map(select(. > 0)) | unique)} + (if $machine_id > 0 then {closed_test_machine_account_id: $machine_id} else {} end)), system: {stopped: false, merges_paused: false}, owners: {}, issues: {}, pull_requests: {}}' \
      > "${clone_dir}/state.json"
  fi

  git -C "$clone_dir" config user.name "contribute-sh-bootstrap"
  git -C "$clone_dir" config user.email "bootstrap@contribute.sh"
  git -C "$clone_dir" add ledger.ndjson state.json trials.json baselines/.gitkeep
  git -C "$clone_dir" commit -m "ledger: initialize orphan ledger branch (repo_id=${repo_id})"
  git -C "$clone_dir" push -u origin ledger
  echo "[bootstrap:b] Initialized orphan 'ledger' branch with ledger.ndjson, state.json, trials.json, baselines/."
}

enable_private_vulnerability_reporting() {
  echo "[bootstrap:c] Enabling Private Vulnerability Reporting on ${REPO}..."
  gh api -X PUT "repos/${REPO}/private-vulnerability-reporting" >/dev/null
  for _ in 1 2 3 4 5; do
    local enabled
    enabled="$(gh api "repos/${REPO}/private-vulnerability-reporting" --jq '.enabled' 2>/dev/null || echo "false")"
    if [[ "$enabled" == "true" ]]; then
      echo "[bootstrap:c] Private Vulnerability Reporting verified enabled=true."
      return 0
    fi
    sleep 2
  done
  echo "[bootstrap:c] WARNING: PVR PUT succeeded (204) but GET still settling; re-check shortly."
}

enforce_merge_commits_and_release_env() {
  echo "[bootstrap:d] Enforcing merge-commits-only settings and configuring production-release environment..."
  gh api -X PATCH "repos/${REPO}" \
    -F allow_merge_commit=true \
    -F allow_squash_merge=false \
    -F allow_rebase_merge=false \
    -F delete_branch_on_merge=true >/dev/null

  local env_payload
  env_payload='{"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}'
  printf '%s' "$env_payload" | gh api -X PUT \
    -H "Accept: application/vnd.github+json" \
    "repos/${REPO}/environments/production-release" --input - >/dev/null

  local existing_branch
  existing_branch="$(gh api "repos/${REPO}/environments/production-release/deployment-branch-policies" 2>/dev/null \
    | jq -r '.branch_policies[]? | select(.name == "main") | .id' | head -n1 || true)"
  if [[ -z "$existing_branch" ]]; then
    gh api -X POST "repos/${REPO}/environments/production-release/deployment-branch-policies" \
      -f name="main" -f type="branch" >/dev/null
  fi
  echo "[bootstrap:d] Merge-commits-only and production-release environment (main-only) configured."
}

attach_classic_branch_protection() {
  if [[ -z "$ARBITER_APP_ID" || ! "$ARBITER_APP_ID" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR (H-6): --arbiter-app-id <int> is required for branch protection (refusing app_id=-1 fallback)." >&2
    exit 1
  fi
  echo "[bootstrap:e-fallback] Attaching Classic Branch Protection on 'main' (enforce_admins=true, strict=true, arbiter/ready + 5 checks)..."
  local checks_json
  checks_json="$(jq -cn --argjson app "$ARBITER_APP_ID" '[
    {"context": "arbiter/ready", "app_id": $app},
    {"context": "scope", "app_id": 15368},
    {"context": "build", "app_id": 15368},
    {"context": "issue-tests", "app_id": 15368},
    {"context": "no-regressions", "app_id": 15368},
    {"context": "size-and-format", "app_id": 15368}
  ]')"

  local payload
  payload="$(jq -cn --argjson checks "$checks_json" '{
    required_status_checks: {
      strict: true,
      checks: $checks
    },
    enforce_admins: true,
    required_pull_request_reviews: null,
    restrictions: null,
    required_linear_history: false,
    allow_force_pushes: false,
    allow_deletions: false
  }')"

  printf '%s' "$payload" | gh api -X PUT \
    -H "Accept: application/vnd.github+json" \
    "repos/${REPO}/branches/main/protection" --input - >/dev/null
  echo "[bootstrap:e-fallback] Classic Branch Protection active on ${REPO}:main."
}

attach_main_ruleset_with_fallback() {
  if [[ -z "$ARBITER_APP_ID" || ! "$ARBITER_APP_ID" =~ ^[1-9][0-9]*$ ]]; then
    echo "ERROR (H-6): --arbiter-app-id <int> is required when protecting main/ledger branches." >&2
    exit 1
  fi
  echo "[bootstrap:e] Configuring Repository Ruleset on 'main' (Arbiter App exclusive push/merge + required arbiter/ready)..."
  local ruleset_name="Arbiter Exclusive Main Protection"
  local existing_id=""
  existing_id="$(gh api "repos/${REPO}/rulesets" 2>/dev/null \
    | jq -r --arg name "$ruleset_name" '.[]? | select(.name == $name) | .id' | head -n1 || true)"

  local bypass_json
  local arbiter_check_json
  bypass_json="$(jq -cn --argjson app "$ARBITER_APP_ID" '[{"actor_id": $app, "actor_type": "Integration", "bypass_mode": "always"}]')"
  arbiter_check_json="$(jq -cn --argjson app "$ARBITER_APP_ID" '{"context": "arbiter/ready", "integration_id": $app}')"

  local payload
  payload="$(jq -cn \
    --arg name "$ruleset_name" \
    --argjson bypass "$bypass_json" \
    --argjson arbiter_check "$arbiter_check_json" '{
    name: $name,
    target: "branch",
    enforcement: "active",
    bypass_actors: $bypass,
    conditions: {
      ref_name: {
        include: ["refs/heads/main"],
        exclude: []
      }
    },
    rules: [
      { type: "deletion" },
      { type: "non_fast_forward" },
      { type: "update" },
      {
        type: "pull_request",
        parameters: {
          required_approving_review_count: 0,
          dismiss_stale_reviews_on_push: false,
          require_code_owner_review: false,
          require_last_push_approval: false,
          required_review_thread_resolution: false
        }
      },
      {
        type: "required_status_checks",
        parameters: {
          strict_required_status_checks_policy: true,
          do_not_enforce_on_create: false,
          required_status_checks: [
            $arbiter_check,
            {"context": "scope", "integration_id": 15368},
            {"context": "build", "integration_id": 15368},
            {"context": "issue-tests", "integration_id": 15368},
            {"context": "no-regressions", "integration_id": 15368},
            {"context": "size-and-format", "integration_id": 15368}
          ]
        }
      }
    ]
  }')"

  local method="POST"
  local endpoint="repos/${REPO}/rulesets"
  if [[ -n "$existing_id" ]]; then
    method="PUT"
    endpoint="repos/${REPO}/rulesets/${existing_id}"
  fi

  if printf '%s' "$payload" | gh api -X "$method" \
    -H "Accept: application/vnd.github+json" \
    "$endpoint" --input - >/dev/null 2>&1; then
    echo "[bootstrap:e] Repository Ruleset '${ruleset_name}' active on ${REPO}:main (Arbiter App exclusive + arbiter/ready)."
  else
    echo "[bootstrap:e] Repository Rulesets unavailable or rejected on this repo tier; falling back to Classic Branch Protection..."
    attach_classic_branch_protection
  fi
}

protect_ledger_branch() {
  echo "[bootstrap:e2] Configuring Repository Ruleset on 'ledger' (Arbiter App exclusive append-only pushes: H-6)..."
  local ruleset_name="Arbiter Exclusive Ledger Protection"
  local existing_id=""
  existing_id="$(gh api "repos/${REPO}/rulesets" 2>/dev/null \
    | jq -r --arg name "$ruleset_name" '.[]? | select(.name == $name) | .id' | head -n1 || true)"

  local bypass_json
  bypass_json="$(jq -cn --argjson app "$ARBITER_APP_ID" '[{"actor_id": $app, "actor_type": "Integration", "bypass_mode": "always"}]')"
  local rs_payload
  rs_payload="$(jq -cn --arg name "$ruleset_name" --argjson bypass "$bypass_json" '{
    name: $name,
    target: "branch",
    enforcement: "active",
    bypass_actors: $bypass,
    conditions: {
      ref_name: {
        include: ["refs/heads/ledger"],
        exclude: []
      }
    },
    rules: [
      { type: "deletion" },
      { type: "non_fast_forward" },
      { type: "update" }
    ]
  }')"

  local method="POST"
  local endpoint="repos/${REPO}/rulesets"
  if [[ -n "$existing_id" ]]; then
    method="PUT"
    endpoint="repos/${REPO}/rulesets/${existing_id}"
  fi

  if printf '%s' "$rs_payload" | gh api -X "$method" \
    -H "Accept: application/vnd.github+json" \
    "$endpoint" --input - >/dev/null 2>&1; then
    echo "[bootstrap:e2] Repository Ruleset '${ruleset_name}' active on ${REPO}:ledger (Arbiter App exclusive)."
  else
    echo "[bootstrap:e2] Ruleset unavailable on ledger; falling back to Classic Branch Protection..."
    local payload='{"required_status_checks":null,"enforce_admins":true,"required_pull_request_reviews":null,"restrictions":null,"allow_force_pushes":false,"allow_deletions":false}'
    printf '%s' "$payload" | gh api -X PUT \
      -H "Accept: application/vnd.github+json" \
      "repos/${REPO}/branches/ledger/protection" --input - >/dev/null || \
      echo "[bootstrap:e2] WARNING: could not apply ledger branch protection (verify ledger branch exists)."
  fi
}

if [[ "$PHASE" == "init" || "$PHASE" == "all" ]]; then
  provision_prt_policy
  init_orphan_ledger_branch
  enable_private_vulnerability_reporting
  enforce_merge_commits_and_release_env
fi

if [[ "$PHASE" == "protect" || "$PHASE" == "all" ]]; then
  attach_main_ruleset_with_fallback
  protect_ledger_branch
fi

echo "[bootstrap] Complete (${REPO}, phase=${PHASE})."
