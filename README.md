# Sauna control (shared web page)

A small, phone-first web page so Aaron, his dad and his brother can each turn the
sauna on/off and set the target temperature, without sharing the MyHarvia app.
The server signs in to Harvia's cloud with Aaron's MyHarvia account, so no old
phone or relay is needed.

## What the page shows
- PIN screen, then a one-time "Who are you?" pick (Aaron / Dad / Brother / other), remembered on that phone.
- Status pill (Off / Heating / Hot), big current temperature in °F.
- "Hot by h:mm" while heating (session start + 60 min), "Hot now" once current >= target, hidden when off.
- Target temperature on a vertical snapping scroll wheel (like the iPhone alarm picker), in °F.
- One big On/Off button. Turning on asks for confirmation first.
- Optional notifications: when someone turns it on, the other phones get e.g. "Dad is taking steam at 8:00 PM".

## How it talks to Harvia
Two unofficial cloud APIs exist; HARVIA_BACKEND=auto tries the classic one first, then MyHarvia 2.

Classic MyHarvia / "MyHarvia for Xenio" (Xenio WiFi panels):
1. GET https://prod.myharvia-cloud.net/{users,device,data}/endpoint -> Cognito pool/client ids and AppSync URLs.
2. AWS Cognito SRP sign-in (eu-west-1) with the MyHarvia email + password -> id token.
3. GraphQL POST with header `authorization: <id token>`:
   - list: `query { getDeviceTree }`
   - state: `getDeviceState(deviceId)` -> reported JSON (active, targetTemp, onTime, statusCodes...)
   - telemetry: `getLatestData(deviceId)` -> JSON (temperature, remainingTime, heatOn...)
   - change: `requestStateChange(deviceId, state: "{\"active\":1|0}")` or `{"targetTemp": <C>}`

MyHarvia 2 (Fenix panels, harvia.io):
1. GET https://api.harvia.io/endpoints
2. POST {generics}/auth/token {username, password} -> idToken; refresh via /auth/refresh
3. GET {device}/devices, GET {device}/devices/state?deviceId=..&subId=C1,
   GET {data}/data/latest-data?deviceId=..&cabinId=C1
4. POST {device}/devices/command {"command":{"type":"SAUNA","state":"on"|"off"}}
   PATCH {device}/devices/target {"temperature": <C>}

Temperatures in both clouds are whole °C; the page converts to °F.

## Environment variables
| Var | Purpose |
|---|---|
| HARVIA_USER / HARVIA_PASS | MyHarvia login. Aaron enters these in Render himself. |
| SAUNA_PIN | Shared PIN for the page. |
| SAUNA_USERS | Optional JSON of per-person PINs, e.g. {"Aaron":"...","Dad":"...","Brother":"..."}. The PIN then identifies the person. |
| SAUNA_NAMES | Names for the "Who are you?" pick (default Aaron,Dad). Brother is never offered. |
| HARVIA_BACKEND | auto (default), xenio, fenix |
| HARVIA_DEVICE_ID | Only if the account has more than one sauna. |
| SAUNA_SESSION_MINUTES | Default 60. |
| SAUNA_MIN_TEMP_F / SAUNA_MAX_TEMP_F | Wheel limits, default 104 / 230. Lower the max if the panel's own max is lower. |
| SAUNA_TZ | Time zone used in notification text (default America/Los_Angeles). |
| VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY / VAPID_SUBJECT | Web Push keys. Push is off if missing. |
| SUPABASE_URL / SUPABASE_SERVICE_KEY | Optional. One Supabase project (not Piper) keeps schedules, push subscriptions, turn-on history, and heat-up memory across sleep. |
| SUPABASE_STATE_TABLE | Optional table name, default `sauna_state`. |
| SAUNA_DATA_DIR | Optional folder for the local JSON notebook. Default `data/` when not running tests. |
| SAUNA_MOCK=1 | Demo mode with a fake sauna; never contacts Harvia. |

## Run locally (demo)
    python -m venv .venv && . .venv/bin/activate
    pip install -r requirements.txt
    SAUNA_MOCK=1 SAUNA_PIN=2468 uvicorn app.main:app --port 8765
    pytest -q

## Make notification keys
    python tools/make_vapid.py
Prints VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY. Put them in Render env vars only.

## Remembering schedules, history, and notifications
Render's free plan wipes the disk whenever the service sleeps. Two ways the
page still keeps schedules, who turned the sauna on, favorites, heat-up memory,
and push subscriptions:

1. **No new account.** The server writes `data/sauna-state.json` while it is
   awake. Each phone also keeps a copy. When the server wakes up empty, the
   first phone to open the page sends that copy back, so schedules and history
   return. Push subscriptions are saved again when that phone opens the page.
   A schedule can only start after a phone has opened the page (or a tick)
   since the last sleep. If the server wakes from a cron tick before any phone
   opens, it does not yet have the schedules.

2. **Optional Supabase** (any project except Piper) remembers even if no phone
   opens after a restart. Create one table, then set `SUPABASE_URL` and
   `SUPABASE_SERVICE_KEY` on Render:

    create table sauna_state (
      id text primary key,
      doc jsonb not null,
      updated_at timestamptz default now()
    );
    alter table sauna_state enable row level security;

The service role key bypasses row level security. Do not use the Piper project.

The measured peak for each session (`peak_f`) is kept with that session, so it
comes back the same way the rest of the history does. Timestamped readings and
visit guesses stay on the server. They are not sent to phones. Search Render
logs for `SAUNA_TEMP` and `SAUNA_VISIT`. A skipped reading is logged as
`SAUNA_TEMP_SKIP`. A power press is logged as `SAUNA_POWER`. While the heater
is on, the server pings its own public `/health` so the free Render service
does not sleep. If the heater is started while the server is already asleep,
logging begins only after something wakes it.

## Safety
Remote starting a sauna heater is only allowed when the heater has its safety
device (door sensor / safety switch). The heater refuses to start if that circuit
is open. Check the room is clear before turning it on from anywhere.
