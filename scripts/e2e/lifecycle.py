# Drives the Alert Engine follow-ups for one farm's open alert. See docs/prod-e2e-testing.md.
# argv: <farm_uuid> <step>...   Times are minutes after the alert's created_at.
#   sweep:<min>            run_schedule_sweep at created_at + min
#   ack:<user>:<min>       acknowledge_alert as the named user
#   resolve:<user>:<min>   resolve_alert (calf_born) as the named user
#   show                   print the alert's notification rows
import datetime as dt
import sys
import uuid

from sqlalchemy import select, text

from app.alerts.lifecycle import acknowledge_alert, resolve_alert
from app.alerts.scheduler import run_schedule_sweep
from app.db import SessionLocal
from app.models import Alert, AlertStatus, User

farm = uuid.UUID(sys.argv[1])
SHOW = text(
    "select n.kind, n.sequence, u.name, n.channel, n.status, n.due_at"
    " from notifications n join users u on u.id = n.user_id"
    " where n.alert_id = :a order by n.kind, n.sequence, u.name, n.channel"
)


def mins(m):
    return dt.timedelta(minutes=float(m))


with SessionLocal() as s:
    alert = s.scalar(
        select(Alert).where(Alert.farm_id == farm, Alert.status != AlertStatus.RESOLVED)
    )
    if alert is None:
        sys.exit("no open alert on this farm")
    aid, t0 = alert.id, alert.created_at
    print("alert", aid, alert.status.value, "created_at", t0)

    def user(name):
        return s.scalar(select(User).where(User.farm_id == farm, User.name == name))

    for step in sys.argv[2:]:
        op, *x = step.split(":")
        try:
            if op == "sweep":
                print(step, "->", run_schedule_sweep(s, now=t0 + mins(x[0])), "rows added")
            elif op == "ack":
                r = acknowledge_alert(s, aid, user(x[0]), now=t0 + mins(x[1]))
                print(step, "-> first_ack =", r.first_ack)
            elif op == "resolve":
                resolve_alert(s, aid, user(x[0]), "calf_born", now=t0 + mins(x[1]))
                print(step, "-> resolved")
            elif op == "show":
                print("--- notifications ---")
                for row in s.execute(SHOW, {"a": aid}):
                    print(*row, sep=" | ")
            s.commit()
        except Exception as e:  # report and continue with the next step
            s.rollback()
            print(step, "-> raised", type(e).__name__, e)
