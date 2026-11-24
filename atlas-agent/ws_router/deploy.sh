#!/usr/bin/env bash
# Wire the Atlas workflow into the existing Protégé WebSocket API (protege-ws, id 1cq0mgn5h0):
#   * SQS queue atlas-agent-queue (+ DLQ)            -> consumed by atlas-agent-ipl
#   * Lambda atlas-ws-router-ipl                      -> new routes atlaschat / atlascases / atlashistory
#   * extra IAM for atlas-agent-ipl                   -> post to connections, read connections table, consume queue
# Existing routes ($connect, $disconnect, sendmessage, createdashboard) and Lambdas are not modified.
set -euo pipefail
export MSYS_NO_PATHCONV=1 AWS_REGION=ap-northeast-1 AWS_DEFAULT_REGION=ap-northeast-1
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)

WS_API_ID=${WS_API_ID:-1cq0mgn5h0}
WS_STAGE=${WS_STAGE:-prod}
AGENT_FN=${AGENT_FN:-atlas-agent-ipl}
AGENT_ROLE=${AGENT_ROLE:-atlas-agent-ipl-role}
API_FN=${API_FN:-atlas-api-ipl}
ROUTER_FN=${ROUTER_FN:-atlas-ws-router-ipl}
ROUTER_ROLE=${ROUTER_ROLE:-atlas-ws-router-ipl-role}
QUEUE=${QUEUE:-atlas-agent-queue}
CONNECTIONS_TABLE=${CONNECTIONS_TABLE:-protege-connections}

ROOT="$(cd "$(dirname "$0")/.." && pwd)"; cd "$ROOT"
WS_ARN="arn:aws:execute-api:ap-northeast-1:${ACCOUNT}:${WS_API_ID}/*"
TABLE_ARN="arn:aws:dynamodb:ap-northeast-1:${ACCOUNT}:table/${CONNECTIONS_TABLE}"

# ── 1. Queues ────────────────────────────────────────────────────────────────
DLQ_URL=$(aws sqs get-queue-url --queue-name "${QUEUE}-dlq" --query QueueUrl --output text 2>/dev/null || aws sqs create-queue --queue-name "${QUEUE}-dlq" --attributes MessageRetentionPeriod=1209600 --query QueueUrl --output text)
DLQ_ARN=$(aws sqs get-queue-attributes --queue-url "$DLQ_URL" --attribute-names QueueArn --query Attributes.QueueArn --output text)
QUEUE_URL=$(aws sqs get-queue-url --queue-name "$QUEUE" --query QueueUrl --output text 2>/dev/null || aws sqs create-queue --queue-name "$QUEUE" --query QueueUrl --output text)
aws sqs set-queue-attributes --queue-url "$QUEUE_URL" --attributes "{\"VisibilityTimeout\":\"960\",\"MessageRetentionPeriod\":\"3600\",\"RedrivePolicy\":\"{\\\"deadLetterTargetArn\\\":\\\"${DLQ_ARN}\\\",\\\"maxReceiveCount\\\":\\\"1\\\"}\"}"
QUEUE_ARN=$(aws sqs get-queue-attributes --queue-url "$QUEUE_URL" --attribute-names QueueArn --query Attributes.QueueArn --output text)
echo "== queue $QUEUE_ARN"

# ── 2. Extra permissions for the agent (consume queue, post to WS, read connections) ─
cat > deploy/agent-ws-policy.json <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["sqs:ReceiveMessage","sqs:DeleteMessage","sqs:GetQueueAttributes","sqs:ChangeMessageVisibility"],"Resource":"${QUEUE_ARN}"},
 {"Effect":"Allow","Action":["execute-api:ManageConnections"],"Resource":"${WS_ARN}"},
 {"Effect":"Allow","Action":["dynamodb:GetItem"],"Resource":"${TABLE_ARN}"}
]}
EOF
aws iam put-role-policy --role-name "$AGENT_ROLE" --policy-name atlas-agent-ws --policy-document file://deploy/agent-ws-policy.json
MAPPING=$(aws lambda list-event-source-mappings --function-name "$AGENT_FN" --event-source-arn "$QUEUE_ARN" --query 'EventSourceMappings[0].UUID' --output text)
if [ -z "$MAPPING" ] || [ "$MAPPING" = "None" ]; then
  echo "== creating SQS trigger on $AGENT_FN"; sleep 8
  aws lambda create-event-source-mapping --function-name "$AGENT_FN" --event-source-arn "$QUEUE_ARN" --batch-size 1 \
    --scaling-config MaximumConcurrency=4 >/dev/null
fi

# ── 3. Router Lambda ─────────────────────────────────────────────────────────
if ! aws iam get-role --role-name "$ROUTER_ROLE" >/dev/null 2>&1; then
  aws iam create-role --role-name "$ROUTER_ROLE" --assume-role-policy-document file://deploy/trust-policy.json >/dev/null
  aws iam attach-role-policy --role-name "$ROUTER_ROLE" --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
  echo "   waiting for IAM propagation"; sleep 12
fi
cat > deploy/router-policy.json <<EOF
{"Version":"2012-10-17","Statement":[
 {"Effect":"Allow","Action":["sqs:SendMessage"],"Resource":"${QUEUE_ARN}"},
 {"Effect":"Allow","Action":["execute-api:ManageConnections"],"Resource":"${WS_ARN}"},
 {"Effect":"Allow","Action":["dynamodb:GetItem"],"Resource":"${TABLE_ARN}"},
 {"Effect":"Allow","Action":["lambda:InvokeFunction"],"Resource":"arn:aws:lambda:ap-northeast-1:${ACCOUNT}:function:${API_FN}"}
]}
EOF
aws iam put-role-policy --role-name "$ROUTER_ROLE" --policy-name atlas-ws-router-access --policy-document file://deploy/router-policy.json
ROUTER_ROLE_ARN=$(aws iam get-role --role-name "$ROUTER_ROLE" --query Role.Arn --output text)
python - <<'PY'
import zipfile, pathlib
out = pathlib.Path("deploy/ws-router.zip")
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    z.write("ws_router/lambda_function.py", "lambda_function.py")
print("  ", out, out.stat().st_size, "bytes")
PY
ENV_JSON="{\"Variables\":{\"ATLAS_QUEUE_URL\":\"${QUEUE_URL}\",\"CONNECTIONS_TABLE\":\"${CONNECTIONS_TABLE}\",\"ATLAS_API_FUNCTION\":\"${API_FN}\"}}"
if aws lambda get-function --function-name "$ROUTER_FN" >/dev/null 2>&1; then
  aws lambda update-function-code --function-name "$ROUTER_FN" --zip-file fileb://deploy/ws-router.zip >/dev/null
  aws lambda wait function-updated --function-name "$ROUTER_FN"
  aws lambda update-function-configuration --function-name "$ROUTER_FN" --environment "$ENV_JSON" --timeout 25 >/dev/null
  aws lambda wait function-updated --function-name "$ROUTER_FN"
else
  aws lambda create-function --function-name "$ROUTER_FN" --runtime python3.12 --handler lambda_function.handler \
    --role "$ROUTER_ROLE_ARN" --zip-file fileb://deploy/ws-router.zip --timeout 25 --memory-size 256 --environment "$ENV_JSON" \
    --description "Atlas WebSocket routes (atlaschat/atlascases/atlashistory) for protege-ws" >/dev/null
  aws lambda wait function-active --function-name "$ROUTER_FN"
fi
ROUTER_ARN=$(aws lambda get-function-configuration --function-name "$ROUTER_FN" --query FunctionArn --output text)
aws lambda add-permission --function-name "$ROUTER_FN" --statement-id "ws-${WS_API_ID}" --action lambda:InvokeFunction \
  --principal apigateway.amazonaws.com --source-arn "$WS_ARN" >/dev/null 2>&1 || true

# ── 4. Routes on the existing WebSocket API ──────────────────────────────────
INTEG_URI="arn:aws:apigateway:ap-northeast-1:lambda:path/2015-03-31/functions/${ROUTER_ARN}/invocations"
INTEG_ID=$(aws apigatewayv2 get-integrations --api-id "$WS_API_ID" --query "Items[?IntegrationUri=='${INTEG_URI}'].IntegrationId | [0]" --output text)
if [ -z "$INTEG_ID" ] || [ "$INTEG_ID" = "None" ]; then
  INTEG_ID=$(aws apigatewayv2 create-integration --api-id "$WS_API_ID" --integration-type AWS_PROXY --integration-uri "$INTEG_URI" --query IntegrationId --output text)
fi
for ROUTE in atlaschat atlascases atlashistory; do
  RID=$(aws apigatewayv2 get-routes --api-id "$WS_API_ID" --query "Items[?RouteKey=='${ROUTE}'].RouteId | [0]" --output text)
  if [ -z "$RID" ] || [ "$RID" = "None" ]; then
    aws apigatewayv2 create-route --api-id "$WS_API_ID" --route-key "$ROUTE" --target "integrations/${INTEG_ID}" >/dev/null
    echo "== route $ROUTE -> $INTEG_ID"
  fi
done
AUTO=$(aws apigatewayv2 get-stage --api-id "$WS_API_ID" --stage-name "$WS_STAGE" --query AutoDeploy --output text)
if [ "$AUTO" != "True" ]; then
  DEP=$(aws apigatewayv2 create-deployment --api-id "$WS_API_ID" --stage-name "$WS_STAGE" --description "atlas routes" --query DeploymentId --output text)
  echo "== deployed $DEP to stage $WS_STAGE"
fi
echo "== done. WebSocket actions: atlaschat {query, caseId?} · atlascases · atlashistory {caseId}"
