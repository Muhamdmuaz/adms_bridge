# ADMS Bridge

Receive **ZKTeco ADMS push** attendance **directly inside your Frappe / ERPNext site** and turn every punch into an HRMS **Employee Checkin**.

```
ZKTeco machine ──(ADMS, HTTPS)──►  https://your-site.frappe.cloud/iclock/cdata  ──►  Employee Checkin
   (factory)                          this app answers the ADMS endpoints            ──►  Attendance ──► Payroll
```

No PC at the factory, no middleware server, no port forwarding: the machine calls out to your site.
Built for **Frappe Cloud** (also works on any self-hosted bench), Frappe / HRMS **v15 and v16**.

> **Status: v0.1, first release.** Logic is unit-tested (protocol parsing, device allow-list, de-duplication, responses),
> but it has not yet been run on a real bench with a real machine. Expect to read **ADMS Bridge Log** on the first run
> and adjust. The machine **must support HTTPS in its ADMS settings** (see Requirements).

## Requirements

- Frappe + **HRMS** v15 or v16 (Employee Checkin comes from HRMS).
- A ZKTeco machine with **ADMS** and, because Frappe Cloud only serves HTTPS, an **HTTPS option** in its
  *Cloud Server Settings*. Check this on the machine before anything else. If there is no HTTPS option, or the
  TLS handshake fails, use a small relay instead (see *Fallback*).
- The machine needs internet through its Ethernet port.

## Install

**Frappe Cloud:** Bench → *Apps* → *Add App* → *Add from GitHub* → pick this repository and the branch that matches your
bench (`version-15` or `version-16`) → *Deploy* → then *Site → Apps → Install App*.

**Self-hosted:**
```bash
bench get-app https://github.com/<you>/adms_bridge --branch version-16
bench --site your-site install-app adms_bridge
```

## Set up (four places)

1. **Employee** → *Attendance Device ID* = the user ID shown on the machine (`007` and `7` are treated as the same).
2. **Shift Type** → *Determine Check-in and Check-out* = **Alternating entries as IN and OUT during the same shift**, and *Enable Auto Attendance*.
3. **ADMS Bridge Settings** → *Devices* → add a row with the machine's **serial number**
   (machine: Menu → System Info → Device Info). Leave *Log Raw Requests* ticked for the first days.
4. **On the machine:** Menu → COMM. → **Cloud Server Settings**
   - Server mode / type: **ADMS**
   - *Enable Domain Name*: **ON**
   - *Server Address*: your site's domain only, e.g. `yourcompany.frappe.cloud` (no `https://`, no path)
   - *Server Port*: **443**, and switch **HTTPS ON** if the menu has it.

Punch a finger/face. Within a minute or two you should see **ADMS Bridge Log** entries and then **Employee Checkin** records.

## What it does with each request

| Machine calls | App does |
|---|---|
| `GET /iclock/cdata` (handshake) | replies with the options text the machine expects |
| `POST /iclock/cdata?table=ATTLOG` | creates Employee Checkins; replies `OK` |
| `GET /iclock/getrequest`, `POST /iclock/devicecmd` | replies `OK` |
| anything from an unlisted serial number | refused (403) and logged once an hour |

- **Safe to re-send.** If the machine re-sends old punches, anything already recorded is skipped
  (same employee within *Ignore Repeat Punch Within*, default 120 s).
- **No punch is lost on errors.** If the database has a problem the request fails with HTTP 500 and the machine retries later.
- **Rejected punches are explained** in the log (inactive employee, no matching Attendance Device ID, ...).
- IN/OUT: by default left blank, so the Shift Type's *Alternating* setting decides. Or choose *From device status*
  (0/4 = IN, 1/5 = OUT) if you use *Strictly based on Log Type*.
- The machine's own clock is used as-is. Keep it on the same time zone as your site (or use *Time Offset*).

## Troubleshooting

| You see | Likely cause |
|---|---|
| No log entries at all | Machine cannot reach the site: DNS/Internet, wrong domain, port, or **HTTPS/TLS not accepted by the machine** (some firmware lacks SNI or newer TLS). Use the machine's *Network Diagnosis*; if HTTPS cannot work, use the relay fallback. |
| `Refused device with serial number ...` | Add that serial under ADMS Bridge Settings → Devices. |
| Handshake logged but no punches arrive | Machine ignored our options. Compare the raw request in the log with `handshake_response()` in `adms_bridge/adms/protocol.py` and adjust. |
| `No Active employee has this Attendance Device ID` | Fill *Attendance Device ID* on Employee (Active employees only). |
| Checkins exist but no Attendance | Shift Type: enable *Auto Attendance*, assign the shift, check *Process Attendance After* and the scheduler. |

## Security

ADMS has **no real authentication**: the serial number is the only identity. This app refuses unknown serial numbers and
only ever *creates* check-ins for existing Active employees, but treat the serial as semi-secret. Switch *Log Raw
Requests* off once things work. Keep Frappe Cloud's HTTPS on (it is by default).

## Fallback (if the machine cannot do HTTPS)

Run a tiny relay that accepts plain-HTTP ADMS from the machine and forwards punches to your site over HTTPS
(`add_log_based_on_employee_field` in HRMS, authenticated with an API key). The protocol helpers in
`adms_bridge/adms/protocol.py` are pure Python and reusable for that.

## Development

```bash
python -m pytest tests        # protocol + request-flow tests; no Frappe needed
```

MIT licensed.
