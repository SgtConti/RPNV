# RNV – Rejseplan Notifikations Værktøj

**In use at [rpnv.dk](https://rpnv.dk)** – free alerts for delayed and cancelled trains in Denmark.

RNV watches train connections between two Danish stations through the
[Rejseplanen API 2.0](https://labs.rejseplan.dk/hc/da/articles/21554723926557-Om-API-2-0)
and notifies you – by email, in your browser, with [ntfy](https://ntfy.sh), Telegram, [Pushover](https://pushover.net),
a Discord webhook or [Gotify](https://gotify.net) – when a train in your time window is **cancelled** or
**delayed** by more than the number of minutes you choose. Each alert links straight to a search for
other connections on rejseplanen.dk.

- **Public site**: anyone can create a notification service – route, weekdays, time window
  (plus an optional return journey), delay threshold and update step, and delivery channel. Every service gets a
  **serial number** (e.g. `7K3M-9QXT-H2PD-W4RC`) that is used later to look up, change, pause or delete it
  (and that its owner can replace at any time).
- **Station search** in a local list of all train, Metro and Letbane stations, imported from
  Rejseplanen's timetable – typing a station name costs no API calls.
- **Admin panel** (`/admin`), protected by **password + TOTP**: dashboard, service management
  (approve, suspend, cancel, delete, new serial number, dry run, test notification), **all settings**,
  event log, email outbox and an API console.
- **Email via SMTP**: serial number and confirmation code, change notices, "forgot my serial number",
  delivery problems and admin alerts.
- **Quota-aware polling**: services on the same route share one API call per check (direct-train
  services even when they pick different train types), routes are only polled around their time
  windows, and the monthly limit is forecast and enforced.
- **Danish and English** user interface, emails and notifications.
- **Docker** deployment; all data lives in one SQLite database in a volume.

## Quick start

```bash
cp .env.example .env            # optional: set RNV_ADMIN_PASSWORD, RNV_API_ACCESS_ID, ...
docker compose up -d --build
docker compose logs rnv          # shows the generated admin password if you did not set one
```

Port 8000 is only published on the server itself (`127.0.0.1`): put a reverse proxy with HTTPS in front
(see [below](#running-behind-a-reverse-proxy-https)), or set `RNV_BIND=0.0.0.0` in `.env` to try RNV from
another computer on your network.

1. Open `http://localhost:8000/admin`, log in and scan the QR code with an authenticator app
   (Aegis, 2FAS, Google Authenticator, 1Password …). The code is required for every login from now on.
2. In **Admin → Settings**:
   - **Rejseplanen API** → *Access ID* (from Rejseplanen Labs), then *Test the API connection*.
     No access ID yet? Switch on **Demo mode** to try everything with simulated trains.
   - **Email (SMTP)** → server, port, security, login and from address, then *Send test email*.
   - **General** → *Public base URL* (needed for links in emails) and *Admin email* (for alerts).
3. Open `http://localhost:8000/`, create a service and send yourself a test notification.

The generated admin password is also stored in `/data/initial-admin-password.txt` until you change it
under **Admin → Security**.

## How monitoring works

A service watches the trains that **leave the departure station inside its time window** on the
selected weekdays, either direct trains only or connections with up to 1–3 changes. A window may pass
midnight (e.g. 23:30–00:30); it counts for the weekday it starts on.

- **Checks start** *lead time* minutes before the window (default 60, at most *Max lead time* –
  4 hours by default, never more than 6) so cancellations are reported before you leave home, and
  continue after the window until the last train has arrived, so arrival delays can be reported too.
  More than an hour before the window a route is only checked every *Check interval long before
  departure* (default 10 min). Outside these periods a route costs no API calls.
- The **delay threshold** can be set between *Min* and *Max delay threshold* (5 and 240 minutes by
  default; never below 5 or above 360). When the admin narrows the lead-time or threshold limits,
  existing services are adjusted to them (a delay alert below a raised threshold is then forgotten
  quietly instead of being followed by a “back on schedule” message).
- The **update step** decides how much a reported delay has to change before the user hears about it
  again – up or down, and also before “back on schedule”. Each service chooses its own (preselected:
  *Default delay update step*, 5 min; at least *Min delay update step*, 3 min; at most 120). Realtime
  forecasts often move by a minute or two, so without it a delay hovering around the threshold would
  produce a “delayed” / “back on schedule” message pair on every swing.
- Trains are followed after their planned departure for *Track trains after departure* minutes, but at
  least as long as the max delay threshold, so a train hours late is not dropped while it still runs.
- **Notifications** are sent when a train is cancelled (or no longer stops at one of your stations,
  or a connection breaks), when the delay reaches the threshold (measured at departure, arrival or
  either), when a reported delay changes by at least the service's update step and – optionally – when
  the train is back on schedule. Nothing is repeated while the situation is unchanged.
- Delay titles say **where the delay applies** (“Departs on time, arrives +5 min”, “En route, arrives 14:35
  (+5 min)”), so nobody comes late for a train that leaves on time (`{delay_text}` in the templates).
- **After the train has left**, “back on schedule” and small delays arrive without a sound on push channels
  (*Priority: train already left*). A delay of at least the threshold plus the update step still rings.
- A train without realtime data is not assumed to be on time: if the data of a delayed or cancelled train
  drops out, the last alert stands until the source reports on the train again.
- **Bad news is sent at once, good news after 6 minutes**: a shorter delay or “back on schedule” must hold that
  long first, because feeds sometimes report a late train as on time for a few minutes.
- **Several trains late at once** (a disruption on the route): when at least *Combine when this many trains
  are late* (default 2) trains of one time window are late or cancelled at the same time, they are reported
  together in one message (“2 trains affected, up to +41 min”) that lists every late train. Until none is late
  any more, a new message (again listing all of them) is only sent for news about a train that has not left
  yet – the user may still be waiting for it – or when the longest delay has at least doubled (by at least the
  update step). Delays of trains that are already running are otherwise stored as told without a message:
  the manage page and the next message show them, and the admin event log lists them at level *debug*.
  When the last late train is back on schedule, one message says so. With four late trains in one morning
  this typically means 5 messages instead of 8, and 3 with a sound instead of 6. Set it to 50 to turn this
  off; several messages of one check are always combined.
- Cancellation, delay and summary messages end with an **“Other connections”** link: a journey search
  on rejseplanen.dk from the departure to the destination station at the train's planned departure
  time. In browsers and on ntfy, Pushover, Discord and Gotify, tapping the notification opens it as well. The link base
  is *Rejseplanen API → Rejseplanen website* (empty = no link); templates use `{alternatives}` (the
  whole line) or `{search_url}` (the bare link).
- Failed deliveries are retried on the next check; after repeated failures the owner gets an email.

Direct trains are fetched with `departureBoard` (with a direction filter and the stop list, which
provides the arrival time at the destination). Connections with changes use `trip`.

## Rejseplanen API and the quota

- Access is requested at Rejseplanen Labs. Non-commercial use allows **50,000 calls per month**.
- RNV uses the JSON format, so the announced 2026-11-25 change (nested notes in XML) does not affect it.
- The default base URL is `https://www.rejseplan.dk/api/` (older examples use `www.rejseplanen.dk`).
  If your access details name another address, change it under *Rejseplanen API*.
- **Sharing**: all services that watch the same route at the same time share one call per check, and
  overlapping time windows are fetched as one span. Direct-train services share the departure board
  even when they select different train types – it is fetched for all of their types and each service
  only sees its own. Connection searches (with changes) are only shared when the options are identical,
  because the journey planner returns different connections for different options.
- **Forecast**: a route watched 07:00–08:30 on weekdays with a 60-minute lead time is checked for
  about 3 hours a day – 90 calls at the default 120-second interval, roughly 2,000 calls a month.
  The dashboard shows the forecast for all active services.
- **Protection**: with *Automatic throttling* the check interval is stretched when the forecast would
  exceed the monthly limit, and polling stops (with an admin alert) when only the reserved calls are
  left – they are kept for the admin tools and for station searches with the API.
- **Station search** uses a local list of all train, Metro and Letbane stations, imported in the
  background from Rejseplanen's GTFS timetable (`https://www.rejseplanen.info/labs/GTFS.zip`, about
  60 MB): shortly after the start and then weekly, downloading only when the file has changed. Searching
  costs no API calls, so nobody can use up the quota by typing station names. Until the first import (or
  with an empty *Station list* setting) searches go to the API instead: cached, and at most 5 % of the
  reserve per hour. *Rejseplanen API* in the settings shows the list's status and can update it right away.
- **API console** (admin): run station searches and route queries and see the parsed trains next to the
  raw response – useful to verify access and data when you first enter the access ID.

## Data sources and fallback

*Train data source* (Admin → Settings → Rejseplanen API) is either the **Rejseplanen API** (default) or
**[Transitous](https://transitous.org)**, a free community journey planner that uses Rejseplanen's GTFS
timetable plus a realtime feed converted from Rejseplanen's event queue.

- Transitous needs no access ID, but its [usage policy](https://transitous.org/api/) asks for open-source,
  non-commercial use, a contact in every request (*Transitous contact* – an email address or website), and
  a visible link to its sources (RNV adds one to the page footer while Transitous is in use). It is best
  effort and may stop serving any client.
- Direct trains use one `/stoptimes` request per check. Connection searches (with changes) use `/plan`,
  which Transitous counts as heavy above 720 requests a day, so RNV stops at 700 a day. `/plan` only
  returns the best connections in its search window, so a slower connection that leaves earlier but
  arrives later can be missing.
- The Rejseplanen quota and its throttling only apply to the Rejseplanen API.

*Fallback when the source is down* (off by default) is either the **Rejseplanen website** – the backend of
rejseplan.dk (`/gate`, its HAFAS interface; unofficial and may change without notice) – or **Transitous**.
When the source cannot be reached or answers with server errors, the poller uses the fallback instead and
tries the source again every 5 minutes. Quota and access ID errors do not trigger it. The admin gets one
alert when it starts and the dashboard shows the data source while it is in use.

Trains are recognised across sources by their number (or line, for S-Tog, Metro and Letbane) and planned
departure, so switching between the source and the fallback does not repeat alerts. Now and then a train
exists in only one source's timetable; it is not monitored while the other source is in use.

## Notification channels

Users pick one channel per service. Under **Admin → Settings → Delivery channels** each can be switched off; a
channel only appears on the public form once it is configured.

| Channel | User needs | Admin setup |
| --- | --- | --- |
| Email | – | SMTP |
| Browser notifications | a browser that supports them; one tap on the service page | none (HTTPS and the *Public base URL*) |
| ntfy | the free ntfy app, subscribed to a random topic | none (ntfy.sh by default, or your own server) |
| Telegram | Telegram; one tap on a connect link | a bot token from @BotFather |
| Pushover | the Pushover app and their user key | an application token from pushover.net |
| Discord | a webhook of a channel on their own Discord server | none |
| Gotify | an application token on a Gotify server | optional default server |

**Browser notifications** use the [Web Push](https://developer.mozilla.org/docs/Web/API/Push_API) standard: no
app, account or third-party service to set up.

- After saving, the owner turns them on in each browser that should show them (at most 10 per service), and can
  remove browsers again on the service page. A browser that has ended its subscription is removed by itself.
- On iPhone and iPad, Apple only allows them for sites on the home screen (iOS 16.4 or later); the page explains how.
- Messages travel through the push service of the browser's maker (Google, Mozilla, Apple, Microsoft), encrypted
  for that browser (RFC 8291), so the push service cannot read them. It keeps them for up to 4 hours while the
  device is offline.
- The site's signing key (VAPID) is created on the first start and lives in the database. Browsers are tied to it,
  so restore a backup rather than starting with an empty database, or everybody has to turn them on again.

Discord webhooks must be `https://discord.com/api/webhooks/…` URLs, so they cannot be used to send
requests elsewhere; mentions such as `@everyone` are disabled. Gotify options:

- **Default Gotify server** – offer your own server to everybody (users then only need a token). It may
  be an internal address such as `http://gotify:80`.
- **Allow own Gotify servers** – let users enter their own server URL.
- **Allow private network addresses** – off by default, so the public form cannot be used to make RNV
  send requests into your internal network. The address is checked when RNV connects, so a host name
  that resolves to another address a moment later (DNS rebinding) does not get through either. Turn it on
  for private installations where users' Gotify servers are on the LAN.

The same applies to own ntfy servers. A saved Gotify or ntfy token is only ever sent to the server it was
entered for: whoever changes the server address has to enter the token again.

Priorities, timeouts and the message texts (*Message templates*, in English and Danish)
are configurable as well.

## Running behind a reverse proxy (HTTPS)

Put RNV behind Caddy, Traefik or nginx with HTTPS, then:

- set `FORWARDED_ALLOW_IPS` to the proxy's address, or to the Docker network it shares with RNV, e.g.
  `172.18.0.0/16` (`docker network inspect <network>` shows the subnet), so client addresses and HTTPS
  are taken from the proxy's `X-Forwarded-*` headers – otherwise all visitors share the proxy's IP in the
  rate limits (the dashboard warns about this);
- avoid `FORWARDED_ALLOW_IPS=*`: it trusts these headers from anybody who can connect to port 8000, who
  could then pick their own IP address and slip past the rate limits. Keep port 8000 closed to the outside
  – the default `RNV_BIND=127.0.0.1`, or no published port at all when the proxy runs in the same Docker
  network. Ports published by Docker bypass host firewalls such as ufw;
- with nginx, use `proxy_set_header X-Forwarded-For $remote_addr;` (`$proxy_add_x_forwarded_for` keeps
  whatever the client sent) and `proxy_set_header X-Forwarded-Proto $scheme;`;
- set *Public base URL* in the admin panel.

Over HTTPS, cookies get the `Secure` flag and the `__Host-` prefix, and responses carry
`Strict-Transport-Security`. Caddy example (Caddy replaces `X-Forwarded-For` headers sent by clients):

```
rnv.example.com {
    reverse_proxy rnv:8000    # Caddy in the same Docker network; on the host itself: localhost:8000
}
```

## Configuration

Everything except the following is changed in **Admin → Settings** and stored in the database.

| Variable | Default | Purpose |
| --- | --- | --- |
| `RNV_ADMIN_PASSWORD` | – | Admin password for the first start, at least 12 characters (otherwise generated) |
| `RNV_BIND` | `127.0.0.1` | Address that `docker-compose.yml` publishes port 8000 on; `0.0.0.0` = reachable from other computers |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Proxies (addresses or networks) whose `X-Forwarded-*` headers are trusted |
| `RNV_PORT` / `RNV_HOST` | `8000` / `0.0.0.0` | Listen address |
| `RNV_DATA_DIR` | `/data` | Database and generated files |
| `RNV_LOG_LEVEL` | `info` | Log level |
| `RNV_ACCESS_LOG` | `false` | HTTP access log (serial numbers in URLs are masked) |
| `TZ` | `Europe/Copenhagen` | Container timezone (RNV itself uses the *Timezone* setting) |
| `RNV_<SETTING>` | – | Initial value of any setting, e.g. `RNV_API_ACCESS_ID`, `RNV_SMTP_HOST`. Only used until the setting is saved once. |

## Operations

```bash
# Database backup while running (then copy it out of the volume). It holds every secret – keep it safe.
docker compose exec rnv python -m rnv backup /data/backup.sqlite3
docker compose cp rnv:/data/backup.sqlite3 .

# Locked out (lost password or authenticator)? Reset password and two-factor authentication:
docker compose exec rnv python -m rnv reset-admin                          # prints a new password
docker compose exec rnv python -m rnv reset-admin --password --keep-totp   # asks for the new password
docker compose exec -T rnv python -m rnv reset-admin --password < pw.txt   # or reads it from stdin

# Change a setting from the command line (picked up within a minute)
docker compose exec rnv python -m rnv set-setting poller_enabled false

# Update
git pull && docker compose up -d --build
```

With a bind mount instead of the named volume, make the directory writable for the container user:
`chown 10001:10001 ./data`.

The container reports itself as unhealthy (`docker ps`) when the web server does not answer or the poller
has made no progress for 15 minutes (`/healthz`).

## Security

- Serial numbers are 80-bit random codes. Owners can replace theirs at any time (*Replace serial number*
  on the service page), which also cuts off every other browser that still knows the old one.
- Rate limits per client on serial lookups, confirmation codes, service creation and changes, test
  notifications and station search; all addresses of an IPv6 /64 count as one client.
- Anybody can type in any email address. Until it is confirmed, a service sends nothing but the
  confirmation, and no address receives more than *Emails per address and day* (default 20) emails
  triggered from the public site. Station names always come from the station list (or the API's search
  results), never from the submitted form. Changed email addresses must be confirmed (configurable).
- Admin: scrypt-hashed password, TOTP with replay protection, server-side sessions with an idle timeout
  and a maximum length, a fresh session id after login, "log out everywhere", login rate limits, a global
  limit on code attempts and an email alert when a wrong code follows a correct password. Browsers that
  have logged in before are exempt from the global limit on password attempts, so a flood of attempts
  cannot lock the admin out. At most two password hashes (64 MiB each) are computed at a time.
- CSRF tokens on all forms (a `__Host-` cookie over HTTPS), and form submissions and station searches that
  browsers mark as coming from another site are refused. Forms are limited to 256 KB; uploads are refused
  before anything is read. Strict Content-Security-Policy, HSTS over HTTPS and other security headers, no
  third-party assets.
- User-supplied Gotify and ntfy servers and the push addresses of browsers must have public addresses, checked
  when connecting; saved tokens are only sent to the server they were entered for; Discord webhooks are limited
  to discord.com.
- The Rejseplanen access ID is never written to logs or error messages, and redirects (which would carry
  it along) are not followed. Logs show serial numbers only shortened (`7K3M-…`), and email subjects never.
- The container runs as an unprivileged user with a read-only file system, no capabilities and memory
  limits; Python packages are locked with hashes, the base image is pinned, and CI audits the
  dependencies every week.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install --no-deps --require-hashes -r requirements-dev.txt
pytest
python tests/i18n_strings.py                                      # public texts without Danish translation
RNV_DATA_DIR=./data RNV_API_DEMO_MODE=true python -m rnv serve    # http://localhost:8000
```

Dependencies are listed in `requirements.in` and `requirements-dev.in`; `requirements.txt` and
`requirements-dev.txt` are lock files (exact versions with hashes) made with [uv](https://docs.astral.sh/uv/) –
the command for each is at its top. To update a package, change its version in the `.in` file and run both
commands. CI (`.github/workflows/ci.yml`) runs the tests on Python 3.11 and 3.13, checks the translations,
audits the locked dependencies with pip-audit (also weekly) and builds and starts the Docker image with the
hardening of `docker-compose.yml`. Dependabot proposes updates of the base image and the CI actions.

| Module | Responsibility |
| --- | --- |
| `rnv/rejseplan.py` | API client and lenient parsing of departure boards, trips and stations |
| `rnv/stationlist.py` | Station list: GTFS import, background updates and local search |
| `rnv/stations.py` | Station search: the station list, or the API with caching |
| `rnv/monitor.py` | Planning (which routes to poll when), disruption detection, poller thread, forecast |
| `rnv/notify.py` | Delivery over all channels, URL checks and message texts |
| `rnv/webpush.py` | Browser notifications: encryption, signing, subscriptions |
| `rnv/telegram.py` | Telegram bot: connect links and chat commands |
| `rnv/i18n.py` | Danish translations of all public texts (`tests/i18n_strings.py` finds missing ones) |
| `rnv/mailer.py` | Email outbox with retries and SMTP delivery |
| `rnv/settings.py` | Settings registry (rendered as the admin settings page) |
| `rnv/web/` | Public and admin pages, server-side sessions, forms |
| `rnv/demo.py` | Simulated API for demo mode |

## Limitations

- The admin panel is in English only.
- RNV runs as a single process (the poller runs inside the web server) – do not start several replicas
  on the same database.

## License

Copyright © 2026 SgtConti

RNV is free software: you can redistribute it and/or modify it under the terms of the
[GNU Affero General Public License](LICENSE) as published by the Free Software Foundation, either version 3 of
the License, or (at your option) any later version. It comes without any warranty.

If you run a **modified** version for others, the license asks you to offer them its source code. Every page links
to the repository and to the license terms (`/license`): set *Admin → Settings → General → Source code* to your
own repository.

[Leaflet](https://leafletjs.com) in `rnv/static/vendor` has its own
[BSD 2-Clause license](rnv/static/vendor/leaflet/LICENSE).
