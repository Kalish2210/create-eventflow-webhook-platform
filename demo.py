"""Exercise a running local instance using synthetic data only."""
import os
import time
import uuid

import httpx


def run():
    prefix = uuid.uuid4().hex[:10]
    with httpx.Client(trust_env=False, base_url="http://127.0.0.1:8000",
                      headers={"X-API-Key": os.environ["EVENTFLOW_KEY"]}) as client:
        for mode in ("normal", "timeout_once", "outage"):
            event = dict(id=prefix+mode, kind="meeting.started", room="studio", mode=mode)
            for duplicate in (False, True):
                response = client.post("/webhooks", json=event).raise_for_status()
                assert response.json()["duplicate"] == duplicate
        for _ in range(30):
            rows = client.get("/events").raise_for_status().json()["events"]
            batch = {r["mode"]: r for r in rows if r["id"].startswith(prefix)}
            if len(batch)==3 and all(r["state"] in ("done","dead") for r in batch.values()):
                break
            time.sleep(.5)
        for mode, expected in [("normal",("done",1)), ("timeout_once",("done",2)), ("outage",("dead",3))]:
            row = batch[mode]
            print(mode, row["state"], row["attempts"], row["duplicates"])
            assert (row["state"],row["attempts"]) == expected and row["duplicates"] == 1


if __name__ == "__main__":
    run()
