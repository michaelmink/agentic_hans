import sys
from datetime import date, timedelta

from agentic_hans.tools.calendar import authorize, calendars, list_events

cmd = sys.argv[1] if len(sys.argv) > 1 else "today"
if cmd == "auth":
    authorize(sys.argv[2] if len(sys.argv) > 2 else None)
elif cmd == "list":
    for name, cal_id in calendars().items():
        print(f"{name:25} {cal_id}")
else:
    d = date.today() + timedelta(days={"today": 0, "tomorrow": 1}.get(cmd, 0))
    print(list_events(d.isoformat(), (d + timedelta(days=7 if cmd == "week" else 0)).isoformat()))
