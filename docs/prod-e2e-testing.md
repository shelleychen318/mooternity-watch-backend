# Production end-to-end testing

How to verify the snapshot upload, event ingestion, and Alert Engine flow against
the deployed backend. Run it after a deploy that touches any of these paths.

The helpers live in [`scripts/e2e/`](../scripts/e2e/): `env.zsh` (shell
functions) and `lifecycle.py` (drives alert acknowledge/resolve and the
notification schedule). Region is **us-east-2**; commands use the `moo-admin`
CLI profile.

> **This writes to production.** Every step is scoped to a dedicated test farm.
> Run the cleanup at the end: nothing delivers notifications yet, but pending
> rows left behind would be sent once a delivery worker ships.

## What can and can't be tested from outside

| Feature | How it's exercised |
|---|---|
| Device auth, upload URL, S3 PUT | HTTP (`curl`) |
| Event ingestion, dedupe, classification | HTTP, results checked with SQL |
| Alert creation and folding into one open alert per farm | HTTP, results checked with SQL |
| Initial notification enqueue | HTTP, results checked with SQL |
| Acknowledge / resolve | `lifecycle.py` in a one-off task (no HTTP route exists yet) |
| 30-minute check-ins, two-hour critical warning | `lifecycle.py` in a one-off task (no worker runs the sweep yet) |
| Notification delivery | Not testable: nothing sends `pending` rows yet |

`lifecycle.py` takes simulated times (minutes after the alert's `created_at`), so
the schedule can be tested without waiting two hours.

## 0. Session setup

Run this in each new shell. Variables do not persist between shells; after
re-sourcing, re-export `KEY` and `FARM` (step 2).

```zsh
cd ~/dev/mooternity-watch-backend
source scripts/e2e/env.zsh      # AWS_PROFILE, region, $BASE, helper functions

# RDS first, then ECS (the app only reports healthy once it reaches the DB)
aws rds start-db-instance --db-instance-identifier moo-backend-db
aws rds wait db-instance-available --db-instance-identifier moo-backend-db   # ~3-5 min
aws ecs update-service --cluster default --service moo-backend-9479 --desired-count 1
aws ecs wait services-stable --cluster default --services moo-backend-9479
curl -s $BASE/health | jq .     # expect environment=production, database=ok

e2e_resolve                     # sets $TD $SUBNET $TASK_SG $RDS_SG $LG $LP
```

If `/health` reports `database: unavailable`, the task's security group probably
changed. Check that the RDS security group still allows it:

```zsh
aws ec2 describe-security-groups --group-ids $RDS_SG \
  --query 'SecurityGroups[0].IpPermissions[].UserIdGroupPairs[].GroupId'
# if $TASK_SG is missing:
aws ec2 authorize-security-group-ingress --group-id $RDS_SG --protocol tcp --port 5432 --source-group $TASK_SG
```

## Database access

### Option A: one-off tasks (default)

RDS only accepts connections from inside the VPC. The `sql` helper runs one
statement in a one-off Fargate task on the prod image (which already has
`MW_DATABASE_URL`) and prints the result from CloudWatch. Each call takes about a
minute. Writes are committed.

```zsh
sql "select version_num from alembic_version"
oneoff alembic current            # oneoff runs any command the same way
```

If the output is empty, the task failed before logging:
`aws ecs describe-tasks --cluster default --tasks <id> --query 'tasks[0].{reason:stoppedReason,code:containers[0].exitCode}'`.

### Option B: direct psql or DBeaver

For interactive sessions. This opens the network, so close it afterwards.

1. Install the client:
   ```zsh
   brew install libpq && export PATH="$(brew --prefix libpq)/bin:$PATH"
   ```
2. Check that the instance is reachable from outside:
   ```zsh
   aws rds describe-db-instances --db-instance-identifier moo-backend-db \
     --query 'DBInstances[0].{public:PubliclyAccessible,host:Endpoint.Address,port:Endpoint.Port}'
   ```
   If `public` is `false`, use Option A. Making the instance public
   (`modify-db-instance --publicly-accessible`, plus public subnets in the DB
   subnet group) changes prod's network exposure and is a separate decision.
3. Allow your IP:
   ```zsh
   MYIP=$(curl -s https://checkip.amazonaws.com)
   aws ec2 authorize-security-group-ingress --group-id $RDS_SG --protocol tcp --port 5432 --cidr $MYIP/32
   ```
4. Connect without printing the secret:
   ```zsh
   PGURL=$(aws secretsmanager get-secret-value --secret-id moo/database-url \
     --query SecretString --output text | sed 's/+psycopg//')
   [[ $PGURL == *\?* ]] || PGURL="$PGURL?sslmode=require"
   psql "$PGURL"
   ```
   For DBeaver, enter the host, port, database, user, and password from that URL,
   with SSL set to `require`.
5. Revoke the rule when done:
   ```zsh
   aws ec2 revoke-security-group-ingress --group-id $RDS_SG --protocol tcp --port 5432 --cidr $MYIP/32
   unset PGURL
   ```

The SQL below works with either option; with Option B, paste it into psql
instead of wrapping it in `sql "..."`.

## 1. Confirm prod runs the code under test

```zsh
D=$(aws ecs describe-tasks --cluster default \
  --tasks $(aws ecs list-tasks --cluster default --service-name moo-backend-9479 --query 'taskArns[0]' --output text) \
  --query 'tasks[0].containers[0].imageDigest' --output text)
aws ecr describe-images --repository-name moo-backend --image-ids imageDigest=$D \
  --query 'imageDetails[0].imagePushedAt'
git log -1 --format=%cI <commit-under-test>   # push time must be later than this
```

If the image is older, redeploy ([deployment.md](deployment.md) → "Redeploying a
new image") and rerun `e2e_resolve`. Then apply and check migrations:

```zsh
oneoff alembic upgrade head
oneoff alembic current       # expect the newest revision in alembic/versions/
oneoff alembic check         # expect "No new upgrade operations detected"
```

## 2. Test fixtures

Use a new farm. Alerts fold per farm, so an open alert on a shared farm would hide
alert creation.

```zsh
oneoff python -m scripts.seed_device --farm-name "E2E Test Farm"
export KEY='<value from the "device key:" line>'

export FARM=$(sql "select f.id from farms f join devices d on d.farm_id=f.id
  where f.name='E2E Test Farm' order by d.created_at desc limit 1" \
  | grep -Eo '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}' | tail -1)
echo "FARM=$FARM"                              # must print a UUID
[[ -n $FARM ]] || { echo "FARM is not set"; return 1 }
```

Add four users, one per channel rule:

```zsh
sql "insert into users (farm_id,name,phone,email) values
 ('$FARM','A','+15550000001','a@example.com'),
 ('$FARM','B',null,'b@example.com'),
 ('$FARM','C',null,null),
 ('$FARM','D','+15550000004',null)"

sql "insert into notification_preferences (user_id,sms_enabled,push_enabled,email_enabled)
 select id,false,true,true  from users where farm_id='$FARM' and name='B' union all
 select id,false,true,false from users where farm_id='$FARM' and name='D'"
```

| User | Setup | Gets |
|---|---|---|
| A | phone + email, no preferences row (defaults: SMS on, email off) | SMS |
| B | email, email enabled | email |
| C | no contact details | nothing |
| D | phone, SMS disabled | nothing |

So every notification tier produces **2 rows: A/sms and B/email**. Push is never
enqueued.

## 3. Snapshot upload

```zsh
# Any JPEG works; the backend never inspects the bytes.
curl -s -o /tmp/cow.jpg https://upload.wikimedia.org/wikipedia/commons/0/0c/Cow_female_black_white.jpg

# 3.1 Missing and bad credentials: expect 401 twice
curl -s -o /dev/null -w '%{http_code}\n' -X POST $BASE/v1/snapshots/upload-url -H 'Content-Type: application/json' -d '{"event_id":"x"}'
curl -s -o /dev/null -w '%{http_code}\n' -X POST $BASE/v1/snapshots/upload-url -H 'Authorization: Bearer nope' -H 'Content-Type: application/json' -d '{"event_id":"x"}'

# 3.2 Valid request: expect key snapshots/$FARM/e2e-001.jpg, ttl_seconds 300
upload_url e2e-001

# 3.3 Path traversal: expect 422
curl -s -w ' %{http_code}\n' -X POST $BASE/v1/snapshots/upload-url -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"event_id":"../x"}'

# 3.4 PUT without Content-Type: expect 200, then the object exists
curl -s -o /dev/null -w '%{http_code}\n' -X PUT --data-binary @/tmp/cow.jpg "$URL"
aws s3api head-object --bucket moo-snapshots-prod --key "$SKEY" --query '{size:ContentLength,at:LastModified}'

# 3.5 PUT with Content-Type: expect <Code>SignatureDoesNotMatch</Code>
upload_url e2e-ct
curl -s -X PUT -H 'Content-Type: image/jpeg' --data-binary @/tmp/cow.jpg "$URL" | grep -o '<Code>.*</Code>'

# 3.6 Expired URL (optional, takes 5 min): expect 403
upload_url e2e-ttl; sleep 305
curl -s -o /dev/null -w '%{http_code}\n' -X PUT --data-binary @/tmp/cow.jpg "$URL"
```

## 4. Event ingestion and alert creation

Upload URLs expire after 300 seconds, so request a fresh one for e2e-001 first:

```zsh
upload_url e2e-001 && curl -s -o /dev/null -w '%{http_code}\n' -X PUT --data-binary @/tmp/cow.jpg "$URL"
```

`event_json <event_id> <event_type> [snapshot_key]` builds a valid payload with a
`legs` detection; pipe it through `jq` to break one field.

| # | Command | Expect |
|---|---|---|
| 4.1 | `event_json e2e-001 calving_detected "$SKEY" \| post_event` | 201; note `received_timestamp` |
| 4.2 | the same command again | 201 with the same `received_timestamp` (dedupe) |
| 4.3 | `event_json e2e-002 calving_detected \| post_event` | 201 |
| 4.4 | `event_json e2e-003 cow_detected \| post_event` | 201 |
| 4.5 | `event_json e2e-004 camera_offline \| post_event; event_json e2e-005 error \| post_event` | 201 twice |
| 4.6 | `event_json e2e-006 calving_detected \| jq -c '.schema_version="2.0"' \| post_event` | 422 |
| 4.7 | `event_json e2e-007 calving_detected \| jq -c '.schema_version="abc"' \| post_event` | 422 |
| 4.8 | `event_json e2e-008 foo \| post_event` | 422 |
| 4.9 | `event_json e2e-009 calving_detected \| jq -c '.confidence=1.5' \| post_event` | 422 |
| 4.10 | `event_json e2e-010 calving_detected \| jq -c '.detections[0].bbox.x=2' \| post_event` | 422 |
| 4.11 | `event_json e2e-011 cow_detected \| jq -c '.schema_version="1.3" \| .extra_field=1' \| post_event` | 201 (unknown fields and newer minors accepted) |
| 4.12 | `event_json e2e-012 cow_detected snapshots/$FARM/never-uploaded.jpg \| post_event` | 201 (the event doesn't check that the snapshot exists) |
| 4.13 | `event_json e2e-013 cow_detected \| curl -s -w ' %{http_code}\n' -X POST $BASE/v1/events -H 'Authorization: Bearer nope' -H 'Content-Type: application/json' -d @-` | 401 |

Check the results:

```zsh
sql "select event_id, event_type, received_timestamp from events where farm_id='$FARM' order by received_timestamp"
# expect 7 rows: e2e-001..005, 011, 012

sql "select id, status, created_at, (select event_id from events e where e.id=a.event_id) as first_event
     from alerts a where farm_id='$FARM'"
# expect 1 row: active, first_event = e2e-001 (e2e-002 folded into it)

sql "select n.kind, n.sequence, u.name, n.channel, n.status from notifications n
     join users u on u.id=n.user_id join alerts a on a.id=n.alert_id
     where a.farm_id='$FARM' order by u.name, n.channel"
# expect: initial|0|A|sms|pending and initial|0|B|email|pending

sql "select last_seen_at from devices where farm_id='$FARM'"   # recent timestamp
```

Logs. App loggers write one JSON object per line (`timestamp`, `level`,
`logger`, `message`, plus the call's `extra` fields), so you can also filter on
fields, e.g. `--filter-pattern '{ $.message = "alert created" }'`. Images built
before JSON logging was added drop all `app.*` INFO lines, so these filters match
nothing on them.

```zsh
since=$(( ($(date +%s)-1800)*1000 ))
aws logs filter-log-events --log-group-name $LG --start-time $since --filter-pattern '"alert created"' --query 'events[].message' --output text
aws logs filter-log-events --log-group-name $LG --start-time $since --filter-pattern '"alert folded"' --query 'events[].message' --output text
aws logs filter-log-events --log-group-name $LG --start-time $since --filter-pattern '"GET /health"' --query 'length(events)'   # expect 0
```

## 5. Alert lifecycle and notification schedule

`lifecycle <step>...` runs `lifecycle.py` against `$FARM`'s open alert. Steps:
`sweep:<min>`, `ack:<user>:<min>`, `resolve:<user>:<min>`, `show`.

**5.1 Schedule while unacknowledged, then resolve** (the alert from step 4):

```zsh
lifecycle show sweep:29 sweep:31 sweep:31 sweep:95 sweep:121 sweep:420 show resolve:A:130 ack:A:131 sweep:140 show
```

| Step | Expect |
|---|---|
| `sweep:29` | 0 rows (nothing due) |
| `sweep:31`, then `sweep:31` | 2 rows, then 0 (idempotent) |
| `sweep:95` | 2 rows with sequence 3; no sequence 2 (missed check-ins aren't backfilled) |
| `sweep:121` | 2 `critical` rows, no check-in 4 |
| `sweep:420` | 0 rows (alerts older than 6 h are skipped as stale) |
| `resolve`, `ack`, `sweep:140` | all rows `cancelled`; ack raises `InvalidTransition`; sweep adds 0 |

**5.2 New event after resolution; acknowledge before two hours:**

```zsh
event_json e2e-020 calving_detected | post_event     # new alert, 2 initial rows
lifecycle sweep:31 ack:A:45 ack:A:46 sweep:61 show resolve:A:130
```

Expect `first_ack = True`, then `first_ack = False`; `sweep:61` adds 0 (alert no
longer active). `show` lists check-in 1 cancelled for A and B, and `critical` for
**A/sms only**, pending, due at `created_at + 2h`.

**5.3 Acknowledged by a user with no channels:**

```zsh
event_json e2e-030 calving_detected | post_event
lifecycle sweep:121 ack:C:122 show resolve:A:130
```

Expect the log line `critical warning has no deliverable channel`, and critical
rows for both A and B still pending.

**5.4 Acknowledged after the sweep queued the critical warning for everyone:**

```zsh
event_json e2e-040 calving_detected | post_event
lifecycle sweep:121 ack:A:125 show resolve:A:130
```

Expect A's critical row pending and B's `cancelled`.

**5.5 Concurrent events create one alert** (the farm has no open alert after 5.4):

```zsh
for i in 1 2 3 4 5; do event_json e2e-05$i calving_detected | post_event & done; wait
sql "select count(*) from alerts where farm_id='$FARM' and status <> 'resolved'"   # expect 1
lifecycle resolve:A:10
```

**Optional real-clock check.** Post a new calving event, wait 31 minutes, then:

```zsh
oneoff python -c 'import datetime as d; from app.db import SessionLocal; from app.alerts.scheduler import run_schedule_sweep; s=SessionLocal(); print(run_schedule_sweep(s, now=d.datetime.now(d.UTC))); s.commit()'
# expect 2; resolve afterwards with: lifecycle resolve:A:40
```

This sweeps **every** farm. Run it only while the test farm is the only one with
an open alert.

## 6. Cleanup and shutdown

```zsh
sql "delete from notifications where alert_id in (select id from alerts where farm_id='$FARM')"
sql "delete from alerts where farm_id='$FARM'"
sql "delete from events where farm_id='$FARM'"
sql "delete from farms where id='$FARM'"       # cascades to users, preferences, devices
aws s3 rm s3://moo-snapshots-prod/snapshots/$FARM/ --recursive

aws ecs update-service --cluster default --service moo-backend-9479 --desired-count 0
aws rds stop-db-instance --db-instance-identifier moo-backend-db
```

If you used database access Option B, confirm you revoked the ingress rule.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `invalid input syntax for type uuid: ""` | `$FARM` is empty. Re-run the `export FARM=...` command in step 2 and check it prints a UUID. |
| `InvalidParameterException: Subnet ID must match` | `e2e_resolve` wasn't run in this shell. |
| `oneoff` prints only `exit code: 1` | Task failed before logging; check `stoppedReason` (see Option A). |
| 401 on every device call | `$KEY` is unset or the device was deleted. |
| 403 on the S3 PUT | URL older than 300 s, or a `Content-Type` header was sent. |
