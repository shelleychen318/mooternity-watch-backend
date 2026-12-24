# Data model

Structured data lives in PostgreSQL, modelled with SQLAlchemy under
[`app/models/`](../app/models) (one module per table) and created by Alembic
migrations. The entities:

| Table | Purpose |
|-------|---------|
| `farms` | Top-level tenant; everything is scoped to a farm. |
| `devices` | Edge devices (holds `device_key` credential + `last_seen_at`). |
| `users` | Producers/operators; feeds notification recipients. |
| `events` | Every detection pushed by a device (unique `event_id`, JSONB payload). |
| `alerts` | Alert lifecycle: `active → acknowledged → resolved`. |
| `notifications` | Outbound notification queue (`pending → sent/failed/cancelled`, with retries). Each row is one tier (`kind` + `sequence`) for one user and channel. |
| `notification_preferences` | Per-user channel settings + quiet hours (one-to-one with a user). |

A few conventions worth knowing when extending the model:

- **UUID primary keys**, generated server-side by Postgres (`gen_random_uuid()`).
- **`events.event_id`** is a device-generated string with a unique constraint —
  it provides database-level idempotency for retried/delayed edge pushes. It is
  distinct from the internal `events.id` UUID.
- **JSONB** columns (`events.detections`, `events.snapshot`, `events.metadata`)
  hold nested, evolving payload sections. The `metadata` column is exposed as the
  Python attribute `event.meta`, because `metadata` is reserved on SQLAlchemy's
  declarative base.
- **Native enum types** back `alerts.status`, `notifications.status`,
  `notifications.channel`, and `notifications.kind`, so invalid values are rejected by the database.
- **One open alert per farm.** A `calving_detected` event folds into the farm's
  open (`active` or `acknowledged`) alert; a new `active` alert is created only
  when none is open. The Alert Engine serializes this per farm with a row lock
  on `farms`, and the partial unique index `uq_alerts_one_open_per_farm`
  (`alerts(farm_id) WHERE status <> 'resolved'`) enforces it in the database.
  Folded events are not linked to the alert; `alerts.event_id` is the event
  that opened it.
- `notifications` doubles as a job queue. `kind` (`initial`, `check_in`,
  `critical`) and `sequence` (`0` unless repeated) identify the tier, and
  `due_at` is when the row may be sent. `(status, due_at)` and
  `(status, next_retry_at)` index the due and retry polls. `cancelled` marks a
  row that should not be sent.
- **Idempotent enqueue.** `uq_notifications_tier` on
  `(alert_id, user_id, channel, kind, sequence)` allows one row per tier per
  recipient channel; enqueue uses `ON CONFLICT DO NOTHING`.
- **Initial notifications.** A new alert enqueues one `initial` row, due now,
  per farm user per enabled channel, in the alert's transaction; folded events
  enqueue none. Quiet hours do not apply. Without a preferences row, SMS is on
  and email off. SMS needs `users.phone`, email needs `users.email`, and push is
  not enqueued.

## Migrations

Migrations are managed with Alembic. See [`alembic/README.md`](../alembic/README.md)
for how to generate and review them — including the Postgres-enum gotcha that
affects any migration adding a native enum column.
