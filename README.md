This job reads the current UniFit plan. It writes the exercises and sets into SparkyFitness. It sends a strength workout to the Garmin watch and schedules the next session.

The plan comes from the Hochschulsport member app. The job calls the same plan pages the app uses. It runs again every Monday, so a later change in the plan replaces the sets.

## Login

The login file is not in git. It has two keys, `UNIFIT_USER` and `UNIFIT_PASSWORD`.

The default path is `~/.config/unifit/login.env`. `UNIFIT_ENV` overrides that path.

## SparkyFitness

`SPARKY_ENV` points at the Sparky env file. The database host defaults to `100.64.0.3` and the port defaults to `15433`. `SPARKY_DB_HOST` and `SPARKY_DB_PORT` override those.

The Garmin upload uses the session Sparky already stored. The job decrypts it inside the `sparkyfitness-server` container and uploads from the `sparkyfitness-garmin` container. Both containers run on the machine that runs the job.

## Run

```
python3 sync.py
```

A status file is written under `~/health/unifit-sync/status.json`, or to `UNIFIT_STATUS`. The status file has no password.

On this homelab the job runs on funbox every Monday at 07:15 Europe/Berlin. The server clock is UTC, so summer runs at 08:15. The database stays on the Pi. The login file on funbox is `/home/ialipour/.config/unifit/login.env`.

```
15 6 * * 1 flock -n /home/ialipour/health/unifit-sync/sync.lock /home/ialipour/health/unifit-sync/venv/bin/python /home/ialipour/health/unifit-sync/sync.py >> /home/ialipour/health/unifit-sync/sync.log 2>&1
```

## What the watch shows

The workout name is `UniFit` plus the plan name. Start that scheduled strength workout. A blank Strength activity has none of the steps.

Garmin has no leg-extension step. That machine is uploaded as a leg press, and the step note says it is the leg extension machine. Chest uses a bench press step. The back extension uses a hyperextension step.

The plan does not name weekdays. The job picks the next day the gym is open. It does not skip holidays.
