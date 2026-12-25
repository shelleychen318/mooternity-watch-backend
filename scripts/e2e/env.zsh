# Source this in zsh before running the prod E2E steps:  source scripts/e2e/env.zsh
# Requires: aws CLI (profile moo-admin), jq >= 1.6, curl.

export AWS_PROFILE=moo-admin
export AWS_REGION=us-east-2
export AWS_PAGER=""
export BASE=https://mo-08942879d73e42cfb4f5fc48690e9775.ecs.us-east-2.on.aws
E2E_DIR=${0:A:h}

# Resolve the service's current task def, subnet, SG and log location.
e2e_resolve() {
  TD=$(aws ecs describe-services --cluster default --services moo-backend-9479 \
    --query "services[0].deployments[?status=='PRIMARY'].taskDefinition | [0]" --output text)
  local net
  net=$(aws ecs describe-services --cluster default --services moo-backend-9479 \
    --query "services[0].deployments[?status=='PRIMARY'].networkConfiguration.awsvpcConfiguration | [0]" --output json)
  SUBNET=$(jq -r '.subnets[0]' <<<"$net")
  TASK_SG=$(jq -r '.securityGroups[0]' <<<"$net")
  LG=$(aws ecs describe-task-definition --task-definition "$TD" \
    --query "taskDefinition.containerDefinitions[?name=='Main'].logConfiguration.options.\"awslogs-group\" | [0]" --output text)
  LP=$(aws ecs describe-task-definition --task-definition "$TD" \
    --query "taskDefinition.containerDefinitions[?name=='Main'].logConfiguration.options.\"awslogs-stream-prefix\" | [0]" --output text)
  RDS_SG=$(aws rds describe-db-instances --db-instance-identifier moo-backend-db \
    --query 'DBInstances[0].VpcSecurityGroups[0].VpcSecurityGroupId' --output text)
  export TD SUBNET TASK_SG LG LP RDS_SG
  print "TD=$TD SUBNET=$SUBNET TASK_SG=$TASK_SG RDS_SG=$RDS_SG"
  print "LG=$LG LP=$LP"
}

# Run one command in a one-off Fargate task inside the VPC and print its logs.
#   oneoff alembic current
#   oneoff python -m scripts.seed_device --farm-name "E2E Test Farm"
oneoff() {
  local overrides arn id code
  overrides=$(jq -nc '{containerOverrides:[{name:"Main",command:$ARGS.positional}]}' --args -- "$@")
  arn=$(aws ecs run-task --cluster default --task-definition "$TD" --launch-type FARGATE --count 1 \
    --network-configuration "awsvpcConfiguration={subnets=[$SUBNET],securityGroups=[$TASK_SG],assignPublicIp=ENABLED}" \
    --overrides "$overrides" --query 'tasks[0].taskArn' --output text) || return 1
  id=${arn##*/}
  print -u2 "task $id started; waiting for it to stop (~1 min)..."
  aws ecs wait tasks-stopped --cluster default --tasks "$arn"
  code=$(aws ecs describe-tasks --cluster default --tasks "$arn" \
    --query 'tasks[0].containers[0].exitCode' --output text)
  sleep 5  # CloudWatch lags the task stop slightly
  aws logs get-log-events --log-group-name "$LG" --log-stream-name "$LP/Main/$id" \
    --start-from-head --query 'events[].message' --output text | tr '\t' '\n'
  print -u2 "exit code: $code"
}

# Run one SQL statement against prod RDS through a one-off task. Commits writes.
#   sql "select version_num from alembic_version"
sql() {
  oneoff python -c '
import sys
from sqlalchemy import text
from app.db import SessionLocal
with SessionLocal() as s:
    r = s.execute(text(sys.argv[1]))
    if r.returns_rows:
        print(" | ".join(r.keys()))
        for row in r:
            print(" | ".join(map(str, row)))
    else:
        print("rows affected:", r.rowcount)
    s.commit()
' "$1"
}

# Post an event JSON body from stdin; prints the body and HTTP status.
post_event() {
  curl -s -w ' HTTP %{http_code}\n' -X POST "$BASE/v1/events" \
    -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d @-
}

# Build a calving/cow/etc. event. Usage: event_json <event_id> <event_type> [snapshot_key]
event_json() {
  local now; now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  jq -nc --arg id "$1" --arg type "$2" --arg key "${3:-}" --arg now "$now" '{
    event_id:$id, schema_version:"1.0", event_type:$type, event_timestamp:$now,
    received_timestamp:null, confidence:0.91,
    snapshot:(if $key == "" then null else
      {url:$key,width:1920,height:1080,format:"jpeg",captured_at:$now} end),
    detections:[{label:"legs",confidence:0.9,bbox:{x:0.1,y:0.1,width:0.3,height:0.3}}],
    metadata:{test:"e2e"}}'
}

# Request an upload URL. Sets URL and SKEY. Usage: upload_url <event_id>
upload_url() {
  local r
  r=$(curl -s -X POST "$BASE/v1/snapshots/upload-url" -H "Authorization: Bearer $KEY" \
    -H 'Content-Type: application/json' -d "$(jq -nc --arg id "$1" '{event_id:$id}')")
  print "$r" | jq .
  URL=$(jq -r .upload_url <<<"$r"); SKEY=$(jq -r .key <<<"$r")
}

# Alert lifecycle / schedule driver (see lifecycle.py). Usage: lifecycle <step> [step...]
lifecycle() { oneoff python -c "$(<"$E2E_DIR/lifecycle.py")" "$FARM" "$@"; }
