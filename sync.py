#!/usr/bin/env python3
"""Copy the current UniFit plan into SparkyFitness and onto the Garmin watch."""

import json
import os
import re
import subprocess
import sys
import urllib.request
import http.cookiejar
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = "https://hsp-sv.uni-saarland.de/akMobilePoint/"
UA = "AK/hochschulsportunisaar/mTP/Android/android"
BERLIN = ZoneInfo("Europe/Berlin")
USER_ID_SQL = 'SELECT id FROM "user" ORDER BY created_at NULLS LAST LIMIT 1'
# Tuesday and Friday close over midday. The other days are one block.
OPEN = {
    0: [(8, 22)],
    1: [(8, 12), (14, 22)],
    2: [(8, 22)],
    3: [(8, 22)],
    4: [(8, 12), (14, 20)],
    5: [(10, 18)],
    6: [(10, 18)],
}

DECRYPT_JS = r"""
const crypto = require('crypto');
let raw = '';
process.stdin.on('data', d => { raw += d; });
process.stdin.on('end', () => {
  const j = JSON.parse(raw);
  const rawKey = process.env.SPARKY_FITNESS_API_ENCRYPTION_KEY || '';
  const hex = rawKey.length === 44
    ? Buffer.from(rawKey, 'base64').toString('hex')
    : rawKey;
  const decipher = crypto.createDecipheriv(
    'aes-256-gcm',
    Buffer.from(hex, 'hex'),
    Buffer.from(j.iv, 'base64')
  );
  decipher.setAuthTag(Buffer.from(j.tag, 'base64'));
  process.stdout.write(decipher.update(j.data, 'base64', 'utf8') + decipher.final('utf8'));
});
"""

GARMIN_PY = r"""
import json, sys
from garminconnect import Garmin
from garminconnect.workout import StrengthWorkout, WorkoutSegment, create_strength_set

payload = json.load(sys.stdin)
garmin = Garmin()
garmin.client.loads(payload["tokens"])
name = payload["name"]
for item in garmin.get_workouts(limit=100) or []:
    if item.get("workoutName") == name and item.get("workoutId"):
        garmin.delete_workout(item["workoutId"])
steps = []
order = 1
for step in payload["steps"]:
    steps.append(create_strength_set(
        step["category"],
        step_order=order,
        sets=step["sets"],
        reps=step["reps"],
        rest_seconds=step["rest"],
        exercise_name=step.get("exercise") or "",
        weight_kg=step.get("weight"),
        description=step["note"],
    ))
    order += 3
workout = StrengthWorkout(
    workoutName=name,
    estimatedDurationInSecs=payload["seconds"],
    workoutSegments=[
        WorkoutSegment(
            segmentOrder=1,
            sportType={"sportTypeId": 5, "sportTypeKey": "strength_training"},
            workoutSteps=steps,
        )
    ],
)
saved = garmin.upload_strength_workout(workout)
workout_id = saved.get("workoutId")
garmin.schedule_workout(workout_id, payload["date"])
pushed = True
try:
    garmin.push_workout_to_device(workout_id)
except Exception:
    pushed = False
json.dump({"workoutId": workout_id, "date": payload["date"], "pushed": pushed}, sys.stdout)
"""


def load_env(path):
    values = {}
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key] = value.strip().strip('"').strip("'")
    return values


def scrub(text, secrets):
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text[:400]


class UniFit:
    def __init__(self, user, password):
        self.user = user
        self.password = password
        jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def _call(self, url, data=None):
        headers = {"User-Agent": UA}
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = urllib.request.Request(url, data=body, headers=headers)
        with self.opener.open(request, timeout=40) as response:
            raw = response.read()
        if data is None:
            return raw
        return json.loads(raw.decode())["d"]

    def login(self):
        self._call(BASE + "StartKunde.aspx?APP=mT&CUST=true")
        answer = self._call(
            BASE + "Login.aspx/DoMemberLogin",
            {"userNick": self.user, "pass": self.password},
        )
        if not answer.get("Logged"):
            raise RuntimeError("UniFit login failed")

    def method(self, page, name, pairs):
        payload = {}
        for index in range(0, len(pairs), 2):
            payload[pairs[index]] = pairs[index + 1]
        return self._call(BASE + page + ".aspx/" + name, payload)


def parse_series(info, weights):
    match = re.search(r"(\d+)\s*Serien", info or "")
    if match:
        return int(match.group(1))
    return len(weights) or 3


def parse_reps(info, values):
    match = re.search(r"(\d+)\s*-\s*(\d+)\s*Wdh", info or "")
    if match:
        return int(match.group(1)), int(match.group(2))
    if values:
        return int(values[0]), int(values[0])
    return 15, 20


def param_map(data):
    found = {}

    def walk(groups):
        for group in groups or []:
            for item in group.get("EinzelParams") or []:
                key = item.get("Name") or item.get("Id")
                if item.get("SetValues"):
                    found[key] = item["SetValues"]
            walk(group.get("ParamGroups"))

    walk(((data or {}).get("Params") or {}).get("Data", {}).get("ParamGroups"))
    return found


def garmin_names(machine):
    name = machine.lower()
    if "leg extension" in name:
        return "SQUAT", "LEG_PRESS"
    if "leg curl" in name:
        return "LEG_CURL", "WEIGHTED_LEG_CURL"
    if "row" in name:
        return "ROW", "SEATED_CABLE_ROW"
    if "abdominal" in name:
        return "SIT_UP", "WEIGHTED_SIT_UP"
    if "chest" in name:
        return "BENCH_PRESS", ""
    if "back extension" in name:
        return "HYPEREXTENSION", "HYPEREXTENSION"
    return "TOTAL_BODY", ""


def exercise_text(machine, sets, low, high, weight, rest, adjusts, params):
    seats = ", ".join(f"{item['Name']} {item['Value']}" for item in adjusts)
    start = (params.get("Ausgangsstellung (°)") or [None])[0]
    end = (params.get("Endstellung (°)") or [None])[0]
    lines = [
        machine,
        f"{sets} series of {low} to {high} reps at {weight:g} kg.",
        f"Rest {rest} seconds between series.",
        "Tempo: 2 seconds up, 0.5 second hold, 2 seconds down, 0.5 second hold.",
    ]
    if seats:
        lines.append("Setup: " + seats + ".")
    if start is not None and end is not None:
        lines.append(f"Range: start {start:g} degrees, finish {end:g} degrees.")
    lines.append("The plan line says this series count. The machine stores the same target on each set.")
    return "\n".join(lines)


def watch_note(machine, sets, low, high, weight, rest, adjusts):
    seats = ", ".join(f"{item['Name']} {item['Value']}" for item in adjusts)
    note = f"{machine}. {sets}x{low}-{high} at {weight:g} kg, rest {rest}s. Tempo 2 / 0.5 / 2 / 0.5."
    if seats:
        note += " Setup: " + seats + "."
    if "leg extension" in machine.lower():
        note = "Leg extension machine, not the leg press. " + note
    return note[:240]


def next_session_day(now):
    start = now.date() + (timedelta(days=1) if now.hour >= 20 else timedelta(0))
    for offset in range(8):
        day = start + timedelta(days=offset)
        if OPEN.get(day.weekday()):
            return day
    return start


def fetch_plan(client):
    root = client.method(
        "StartKunde",
        "GetData",
        ["userNick", "", "pass", "", "studioCode", ""],
    )
    unifit = next(item for item in root["Menu"] if item.get("Title") == "Uni-Fit")
    home = client.method("StartMenu", "GetMenu", ["parentId", unifit["Id"]])
    training = next(item for item in home["Menu"] if item["Kind"] == 11)
    plan_id = training["Para"]
    plan = client.method("TrainPlan", "getPlan", ["planID", plan_id])
    plane = client.method("TrainPlane", "getPlane", ["zyklusID", ""])
    exercises = []
    for item in plan["Elemente"]:
        detail = client.method(
            "TrainUbung",
            "getUbungData",
            ["planUbungIDMode", item["Id"] + ",para"],
        )
        params = param_map(detail)
        weights = [float(value) for value in params.get("Gewicht") or []]
        weight = weights[0] if weights else 0
        sets = parse_series(item.get("Info") or "", weights)
        low, high = parse_reps(item.get("Info") or "", params.get("Minimum") or [])
        rest_values = params.get("Dauer (s)") or [45]
        rest = int(float(rest_values[0]))
        adjusts = [
            {"Name": entry["Name"], "Value": entry["Value"]}
            for entry in detail.get("Adjusts") or []
        ]
        exercises.append(
            {
                "source_id": item["Id"],
                "name": item["Name"],
                "done_today": bool(item.get("DoneToday")),
                "sets": sets,
                "low": low,
                "high": high,
                "weight": weight,
                "rest": rest,
                "adjusts": adjusts,
                "text": exercise_text(
                    item["Name"], sets, low, high, weight, rest, adjusts, params
                ),
            }
        )
    valid = ""
    current = (plane.get("Plane") or [{}])[0]
    valid_match = re.search(r"(\d{2}\.\d{2}\.\d{4})", current.get("ValidInfo") or "")
    if valid_match:
        valid = datetime.strptime(valid_match.group(1), "%d.%m.%Y").date().isoformat()
    cycle = (plane.get("AktZyklus") or {}).get("Name") or ""
    return {
        "plan_id": plan_id,
        "plan_name": plan["AktPlan"]["Name"],
        "minutes": plan["AktPlan"].get("Info") or "",
        "cycle": cycle,
        "valid_until": valid,
        "exercises": exercises,
    }


def upsert(connection, plan, secrets):
    with connection.cursor() as cursor:
        cursor.execute(USER_ID_SQL)
        user_id = cursor.fetchone()[0]
        preset_name = "UniFit " + plan["plan_name"]
        done = [item["name"] for item in plan["exercises"] if item["done_today"]]
        open_names = [item["name"] for item in plan["exercises"] if not item["done_today"]]
        description = "\n".join(
            [
                "UniFit plan " + plan["plan_id"],
                plan["cycle"] + ". Valid through " + (plan["valid_until"] or "the date in the app") + ".",
                plan["minutes"] + ". One session. The plan does not name weekdays.",
                "Gym hours: Mon 8-22, Tue 8-12 and 14-22, Wed 8-22, Thu 8-22, Fri 8-12 and 14-20, Sat 10-18, Sun 10-18.",
                "Done on the last read: " + (", ".join(done) or "none") + ".",
                "Still open: " + (", ".join(open_names) or "none") + ".",
                "Start the scheduled Garmin strength workout. It is indoor, so GPS stays off.",
            ]
        )
        cursor.execute(
            "SELECT id FROM workout_presets WHERE user_id = %s AND name = %s",
            (user_id, preset_name),
        )
        row = cursor.fetchone()
        if row:
            preset_id = row[0]
            cursor.execute(
                "UPDATE workout_presets SET description = %s, updated_at = now() WHERE id = %s",
                (description, preset_id),
            )
        else:
            cursor.execute(
                """
                INSERT INTO workout_presets (user_id, name, description, is_public)
                VALUES (%s, %s, %s, false)
                RETURNING id
                """,
                (user_id, preset_name, description),
            )
            preset_id = cursor.fetchone()[0]
        cursor.execute(
            """
            DELETE FROM workout_preset_exercise_sets
            WHERE workout_preset_exercise_id IN (
                SELECT id FROM workout_preset_exercises WHERE workout_preset_id = %s
            )
            """,
            (preset_id,),
        )
        cursor.execute(
            "DELETE FROM workout_preset_exercises WHERE workout_preset_id = %s",
            (preset_id,),
        )
        for index, item in enumerate(plan["exercises"]):
            cursor.execute(
                """
                INSERT INTO exercises (
                    name, category, description, instructions, user_id, is_custom,
                    source, source_id, modality, equipment, level
                )
                VALUES (%s, 'strength', %s, %s, %s, true, 'unifit', %s, 'weight_reps',
                        'Life Fitness machine', 'beginner')
                ON CONFLICT (user_id, source, source_id)
                WHERE source IS NOT NULL AND source_id IS NOT NULL
                DO UPDATE SET
                    name = EXCLUDED.name,
                    description = EXCLUDED.description,
                    instructions = EXCLUDED.instructions,
                    updated_at = now()
                RETURNING id
                """,
                (item["name"], item["text"], item["text"], user_id, item["source_id"]),
            )
            exercise_id = cursor.fetchone()[0]
            cursor.execute(
                """
                INSERT INTO workout_preset_exercises (
                    workout_preset_id, exercise_id, sort_order, rep_goal, equipment_brand
                )
                VALUES (%s, %s, %s, %s, 'Life Fitness')
                RETURNING id
                """,
                (preset_id, exercise_id, index, item["high"]),
            )
            link_id = cursor.fetchone()[0]
            for number in range(1, item["sets"] + 1):
                cursor.execute(
                    """
                    INSERT INTO workout_preset_exercise_sets (
                        workout_preset_exercise_id, set_number, set_type, reps, weight, rest_time, notes
                    )
                    VALUES (%s, %s, 'Working Set', %s, %s, %s, %s)
                    """,
                    (
                        link_id,
                        number,
                        item["low"],
                        item["weight"],
                        item["rest"],
                        f"{item['low']} to {item['high']} reps",
                    ),
                )
        end_date = plan["valid_until"] or None
        cursor.execute(
            "SELECT id FROM workout_plan_templates WHERE user_id = %s AND plan_name = 'UniFit'",
            (user_id,),
        )
        row = cursor.fetchone()
        if row:
            template_id = row[0]
            cursor.execute(
                """
                UPDATE workout_plan_templates
                SET description = %s, end_date = %s, is_active = true, updated_at = now()
                WHERE id = %s
                """,
                (description, end_date, template_id),
            )
        else:
            cursor.execute(
                """
                INSERT INTO workout_plan_templates (
                    user_id, plan_name, description, start_date, end_date, is_active,
                    schedule_type, entry_mode
                )
                VALUES (%s, 'UniFit', %s, CURRENT_DATE, %s, true, 'sequential', 'prompt')
                RETURNING id
                """,
                (user_id, description, end_date),
            )
            template_id = cursor.fetchone()[0]
        cursor.execute(
            "DELETE FROM workout_plan_template_assignments WHERE template_id = %s",
            (template_id,),
        )
        cursor.execute(
            """
            INSERT INTO workout_plan_template_assignments (
                template_id, workout_preset_id, sort_order, session_index, session_name
            )
            VALUES (%s, %s, 0, 1, %s)
            """,
            (template_id, preset_id, preset_name[:100]),
        )
    connection.commit()
    return preset_name


def push_garmin(connection, plan, session_day, secrets):
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT encrypted_garth_dump, garth_dump_iv, garth_dump_tag
            FROM external_data_providers
            WHERE provider_type = 'garmin' AND is_active
            LIMIT 1
            """
        )
        row = cursor.fetchone()
    if not row or not row[0]:
        return {"skipped": "no garmin session"}
    decrypt = subprocess.run(
        ["docker", "exec", "-i", "sparkyfitness-server", "node", "-e", DECRYPT_JS],
        input=json.dumps({"data": row[0], "iv": row[1], "tag": row[2]}).encode(),
        capture_output=True,
        check=False,
    )
    if decrypt.returncode != 0:
        raise RuntimeError("garmin session decrypt failed")
    steps = []
    for item in plan["exercises"]:
        category, exercise = garmin_names(item["name"])
        steps.append(
            {
                "category": category,
                "exercise": exercise,
                "sets": item["sets"],
                "reps": item["high"],
                "rest": item["rest"],
                "weight": item["weight"],
                "note": watch_note(
                    item["name"],
                    item["sets"],
                    item["low"],
                    item["high"],
                    item["weight"],
                    item["rest"],
                    item["adjusts"],
                ),
            }
        )
    payload = {
        "tokens": decrypt.stdout.decode(),
        "name": "UniFit " + plan["plan_name"],
        "seconds": 42 * 60,
        "date": session_day.isoformat(),
        "steps": steps,
    }
    upload = subprocess.run(
        ["docker", "exec", "-i", "sparkyfitness-garmin", "python", "-c", GARMIN_PY],
        input=json.dumps(payload).encode(),
        capture_output=True,
        check=False,
    )
    if upload.returncode != 0:
        raise RuntimeError(scrub(upload.stderr.decode() or "garmin upload failed", secrets))
    return json.loads(upload.stdout.decode())


def main():
    home = Path.home()
    login = load_env(os.environ.get("UNIFIT_ENV", home / ".config/unifit/login.env"))
    sparky = load_env(os.environ.get("SPARKY_ENV", "/home/ialipour/health/sparky/.env"))
    secrets = [login.get("UNIFIT_USER", ""), login.get("UNIFIT_PASSWORD", ""), sparky.get("SPARKY_FITNESS_DB_PASSWORD", "")]
    import psycopg

    client = UniFit(login["UNIFIT_USER"], login["UNIFIT_PASSWORD"])
    client.login()
    plan = fetch_plan(client)
    secrets.append(plan["plan_id"])
    now = datetime.now(BERLIN)
    session_day = next_session_day(now)
    status = {
        "updated": now.isoformat(timespec="seconds"),
        "plan": plan["plan_name"],
        "cycle": plan["cycle"],
        "valid_until": plan["valid_until"],
        "exercises": [
            {
                "name": item["name"],
                "sets": item["sets"],
                "reps": f"{item['low']}-{item['high']}",
                "kg": item["weight"],
                "done_today": item["done_today"],
            }
            for item in plan["exercises"]
        ],
        "next_session": session_day.isoformat(),
    }
    with psycopg.connect(
        host=os.environ.get("SPARKY_DB_HOST", "100.64.0.3"),
        port=int(os.environ.get("SPARKY_DB_PORT", "15433")),
        dbname=sparky["SPARKY_FITNESS_DB_NAME"],
        user=sparky["SPARKY_FITNESS_DB_USER"],
        password=sparky["SPARKY_FITNESS_DB_PASSWORD"],
    ) as connection:
        status["preset"] = upsert(connection, plan, secrets)
        try:
            status["garmin"] = push_garmin(connection, plan, session_day, secrets)
        except Exception as error:
            status["garmin_error"] = scrub(str(error), secrets)
    out = Path(os.environ.get("UNIFIT_STATUS", home / "health/unifit-sync/status.json"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(status, indent=2) + "\n")
    print(json.dumps({k: status[k] for k in ("plan", "valid_until", "next_session", "garmin", "garmin_error") if k in status}))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        secrets = []
        try:
            secrets = list(load_env(os.environ.get("UNIFIT_ENV", Path.home() / ".config/unifit/login.env")).values())
        except Exception:
            secrets = []
        print(type(error).__name__ + ": " + scrub(str(error), secrets), file=sys.stderr)
        raise SystemExit(1)
