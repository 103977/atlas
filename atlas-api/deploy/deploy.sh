#!/usr/bin/env bash
# Deploy atlas-api as its own Lambda + HTTP API in ap-northeast-1.
# Never touches API-IPL. Safe to re-run: creates what is missing, updates what exists.
#
#   bash deploy/deploy.sh            # build zip, create/update Lambda, create/update HTTP API
#   bash deploy/deploy.sh migrate    # also run schema migration + CPC title load (idempotent)
#
# Requirements: aws cli v2 with permissions for iam, lambda, apigatewayv2, ssm; python 3.
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash on Windows: do not rewrite /atlas/... or .../* arguments as paths

export AWS_REGION=ap-northeast-1 AWS_DEFAULT_REGION=ap-northeast-1
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)

FN_NAME=${FN_NAME:-atlas-api-ipl}
ROLE_NAME=${ROLE_NAME:-atlas-api-ipl-role}
API_NAME=${API_NAME:-atlas-api}
SOURCE_FN=${SOURCE_FN:-API-IPL}                       # DB env vars are copied from here
LAYER_ARN=${LAYER_ARN:-arn:aws:lambda:ap-northeast-1:${ACCOUNT}:layer:ipl-api-deps:6}
SUBNETS=${SUBNETS:-subnet-8d2292c5}                   # same subnet as API-IPL
SG=${SG:-sg-0d1b0b7b903c7fe6e}                        # ipl-glue-sg: already allowed by the DB security group
API_KEY_PARAM=${API_KEY_PARAM:-/atlas/api_key}        # SSM SecureString holding the x-api-key value
MEMORY=${MEMORY:-2048}
TIMEOUT=${TIMEOUT:-900}

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

echo "== account $ACCOUNT, function $FN_NAME"

# ── 1. IAM role ──────────────────────────────────────────────────────────────
if ! aws iam get-role --role-name "$ROLE_NAME" >/dev/null 2>&1; then
  echo "== creating role $ROLE_NAME"
  aws iam create-role --role-name "$ROLE_NAME" \
    --assume-role-policy-document file://deploy/trust-policy.json \
    --description "Execution role for atlas-api-ipl (Atlas agent data API)" >/dev/null
  aws iam attach-role-policy --role-name "$ROLE_NAME" \
    --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
  aws iam attach-role-policy --role-name "$ROLE_NAME" \
    --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole
  echo "   waiting for IAM propagation"; sleep 12
fi
ROLE_ARN=$(aws iam get-role --role-name "$ROLE_NAME" --query Role.Arn --output text)

# ── 2. API key in SSM (created once) ─────────────────────────────────────────
if ! aws ssm get-parameter --name "$API_KEY_PARAM" --with-decryption >/dev/null 2>&1; then
  echo "== creating SSM parameter $API_KEY_PARAM"
  KEY=$(python -c "import secrets; print(secrets.token_urlsafe(32))")
  aws ssm put-parameter --name "$API_KEY_PARAM" --type SecureString --value "$KEY" \
    --description "x-api-key for atlas-api-ipl" >/dev/null
fi
API_KEY=$(aws ssm get-parameter --name "$API_KEY_PARAM" --with-decryption --query Parameter.Value --output text)

# ── 3. DB connection env copied from the existing API Lambda ─────────────────
DB_ENV_JSON=$(aws lambda get-function-configuration --function-name "$SOURCE_FN" \
  --query 'Environment.Variables' --output json)
ENV_JSON=$(python - "$DB_ENV_JSON" "$API_KEY" <<'PY'
import json, sys
src = json.loads(sys.argv[1]); key = sys.argv[2]
keep = {k: src[k] for k in ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASS", "DB_NAME") if k in src}
keep["ATLAS_API_KEY"] = key
keep["DB_STATEMENT_TIMEOUT_MS"] = "25000"   # below the 30s API Gateway limit so clients get a JSON error, not a 503
print(json.dumps({"Variables": keep}))
PY
)

# ── 4. Build zip ─────────────────────────────────────────────────────────────
echo "== building zip"
python - <<'PY'
import zipfile, pathlib
root = pathlib.Path(".")
out = root / "deploy" / "atlas-api.zip"
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for p in sorted((root / "src").glob("*.py")):
        z.write(p, p.name)
    z.write(root / "src" / "schema.sql", "schema.sql")
    z.write(root / "data" / "cpc_subclasses.txt", "cpc_subclasses.txt")
    z.write(root / "data" / "cpc_groups.tsv.gz", "cpc_groups.tsv.gz")
print("  ", out, out.stat().st_size, "bytes")
PY

# ── 5. Lambda create / update ────────────────────────────────────────────────
if aws lambda get-function --function-name "$FN_NAME" >/dev/null 2>&1; then
  echo "== updating $FN_NAME code"
  aws lambda update-function-code --function-name "$FN_NAME" --zip-file fileb://deploy/atlas-api.zip >/dev/null
  aws lambda wait function-updated --function-name "$FN_NAME"
  echo "== updating $FN_NAME configuration"
  aws lambda update-function-configuration --function-name "$FN_NAME" \
    --environment "$ENV_JSON" --memory-size "$MEMORY" --timeout "$TIMEOUT" \
    --layers "$LAYER_ARN" >/dev/null
  aws lambda wait function-updated --function-name "$FN_NAME"
else
  echo "== creating $FN_NAME"
  aws lambda create-function --function-name "$FN_NAME" \
    --runtime python3.12 --architectures x86_64 --handler lambda_function.handler \
    --role "$ROLE_ARN" --zip-file fileb://deploy/atlas-api.zip \
    --memory-size "$MEMORY" --timeout "$TIMEOUT" --layers "$LAYER_ARN" \
    --vpc-config "SubnetIds=$SUBNETS,SecurityGroupIds=$SG" \
    --environment "$ENV_JSON" \
    --description "Atlas agent data/state API (populations, cases, CPC, patents). Sibling of API-IPL." >/dev/null
  aws lambda wait function-active --function-name "$FN_NAME"
fi
FN_ARN=$(aws lambda get-function-configuration --function-name "$FN_NAME" --query FunctionArn --output text)

# ── 6. HTTP API (payload v2, $default stage) ─────────────────────────────────
API_ID=$(aws apigatewayv2 get-apis --query "Items[?Name=='$API_NAME'].ApiId | [0]" --output text)
if [ -z "$API_ID" ] || [ "$API_ID" = "None" ]; then
  echo "== creating HTTP API $API_NAME"
  API_ID=$(aws apigatewayv2 create-api --name "$API_NAME" --protocol-type HTTP \
    --target "$FN_ARN" --description "Atlas agent data API" --query ApiId --output text)
  aws lambda add-permission --function-name "$FN_NAME" --statement-id "apigw-$API_ID" \
    --action lambda:InvokeFunction --principal apigateway.amazonaws.com \
    --source-arn "arn:aws:execute-api:ap-northeast-1:${ACCOUNT}:${API_ID}/*" >/dev/null
fi
API_URL=$(aws apigatewayv2 get-api --api-id "$API_ID" --query ApiEndpoint --output text)

# ── 7. Optional migration ────────────────────────────────────────────────────
if [ "${1:-}" = "migrate" ]; then
  for action in migrate load_cpc_titles load_cpc_group_titles; do
    echo "== admin: $action"
    aws lambda invoke --function-name "$FN_NAME" --cli-binary-format raw-in-base64-out \
      --payload "{\"atlas_admin\":\"$action\"}" deploy/out-$action.json >/dev/null
    cat deploy/out-$action.json; echo
  done
fi

echo
echo "== done"
echo "   Lambda : $FN_ARN"
echo "   API    : $API_URL   (header x-api-key from SSM $API_KEY_PARAM)"
echo "   Health : curl $API_URL/health"
