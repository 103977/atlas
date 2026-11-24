#!/usr/bin/env bash
# Deploy atlas-agent (Main Agent + 7 Sub Agents) as its own Lambda in ap-northeast-1.
# Idempotent. Does not touch API-IPL, atlas-api-ipl, or any Protégé resource.
set -euo pipefail
export MSYS_NO_PATHCONV=1
export AWS_REGION=ap-northeast-1 AWS_DEFAULT_REGION=ap-northeast-1
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)

FN_NAME=${FN_NAME:-atlas-agent-ipl}
ROLE_NAME=${ROLE_NAME:-atlas-agent-ipl-role}
API_FN=${API_FN:-atlas-api-ipl}
NCBI_SOURCE_FN=${NCBI_SOURCE_FN:-worker-ipl}          # NCBI key/email copied from the existing worker
MEMORY=${MEMORY:-1024}
TIMEOUT=${TIMEOUT:-900}

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
echo "== account $ACCOUNT, function $FN_NAME"

# ── 1. IAM role: logs + Bedrock invoke + invoke atlas-api and self ───────────
if ! aws iam get-role --role-name "$ROLE_NAME" >/dev/null 2>&1; then
  echo "== creating role $ROLE_NAME"
  aws iam create-role --role-name "$ROLE_NAME" --assume-role-policy-document file://deploy/trust-policy.json \
    --description "Execution role for atlas-agent-ipl (Atlas Main Agent + Sub Agents)" >/dev/null
  aws iam attach-role-policy --role-name "$ROLE_NAME" --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
  echo "   waiting for IAM propagation"; sleep 12
fi
cat > deploy/inline-policy.json <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"], "Resource": "*"},
    {"Effect": "Allow", "Action": ["lambda:InvokeFunction"],
     "Resource": ["arn:aws:lambda:ap-northeast-1:${ACCOUNT}:function:${API_FN}",
                  "arn:aws:lambda:ap-northeast-1:${ACCOUNT}:function:${FN_NAME}"]}
  ]
}
EOF
aws iam put-role-policy --role-name "$ROLE_NAME" --policy-name atlas-agent-access --policy-document file://deploy/inline-policy.json
ROLE_ARN=$(aws iam get-role --role-name "$ROLE_NAME" --query Role.Arn --output text)

# ── 2. Environment ───────────────────────────────────────────────────────────
NCBI_JSON=$(aws lambda get-function-configuration --function-name "$NCBI_SOURCE_FN" --query 'Environment.Variables' --output json 2>/dev/null || echo '{}')
ENV_JSON=$(python - "$NCBI_JSON" "$API_FN" <<'PY'
import json, sys, os
src = json.loads(sys.argv[1]) if sys.argv[1] else {}
env = {"ATLAS_API_FUNCTION": sys.argv[2]}
for k in ("NCBI_API_KEY", "NCBI_EMAIL"):
    if src.get(k): env[k] = src[k]
for k in ("MODEL_FAST", "MODEL_BALANCED", "MODEL_DEEP", "DEEP_EFFORT", "WEB_ALLOWLIST", "ATLAS_PRICING_JSON", "PUBMED_ENABLED"):
    if os.environ.get(k): env[k] = os.environ[k]
print(json.dumps({"Variables": env}))
PY
)

# ── 3. Build zip ─────────────────────────────────────────────────────────────
echo "== building zip"
python - <<'PY'
import zipfile, pathlib
root = pathlib.Path(".")
out = root / "deploy" / "atlas-agent.zip"
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for p in sorted((root / "src").glob("*.py")):
        z.write(p, p.name)
    for p in sorted((root / "src" / "prompts").glob("*.md")):
        z.write(p, f"prompts/{p.name}")
print("  ", out, out.stat().st_size, "bytes")
PY

# ── 4. Lambda create / update (no VPC: needs Bedrock + whitelisted web) ──────
if aws lambda get-function --function-name "$FN_NAME" >/dev/null 2>&1; then
  echo "== updating $FN_NAME"
  aws lambda update-function-code --function-name "$FN_NAME" --zip-file fileb://deploy/atlas-agent.zip >/dev/null
  aws lambda wait function-updated --function-name "$FN_NAME"
  aws lambda update-function-configuration --function-name "$FN_NAME" --environment "$ENV_JSON" \
    --memory-size "$MEMORY" --timeout "$TIMEOUT" >/dev/null
  aws lambda wait function-updated --function-name "$FN_NAME"
else
  echo "== creating $FN_NAME"
  aws lambda create-function --function-name "$FN_NAME" --runtime python3.12 --architectures x86_64 \
    --handler lambda_function.handler --role "$ROLE_ARN" --zip-file fileb://deploy/atlas-agent.zip \
    --memory-size "$MEMORY" --timeout "$TIMEOUT" --environment "$ENV_JSON" \
    --description "Atlas Main Agent + 7 Sub Agents (patent landscape workflow). Calls atlas-api-ipl and Bedrock." >/dev/null
  aws lambda wait function-active --function-name "$FN_NAME"
fi

echo "== ping"
aws lambda invoke --function-name "$FN_NAME" --cli-binary-format raw-in-base64-out --payload '{"atlas_admin":"ping"}' deploy/out-ping.json >/dev/null
cat deploy/out-ping.json; echo
echo "== done: $FN_NAME   (chat: python chat.py \"your message\")"
