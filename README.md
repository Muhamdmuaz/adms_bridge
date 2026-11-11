# ADMS Bridge

Receive **ZKTeco ADMS push** attendance **directly inside your Frappe / ERPNext site** and turn every punch into an HRMS **Employee Checkin**.

```
ZKTeco machine ──(ADMS, HTTPS)──►  https://your-site.frappe.cloud/iclock/cdata  ──►  Employee Checkin
   (factory)                          this app answers the ADMS endpoints            ──►  Attendance ──► Payroll
```

No PC at the factory, no middleware server, no port forwarding: the machine calls out to your site.
Frappe / HRMS **v15 and v16**.

> **Status: v0.13.0.** Cross-checked against ZKTeco's PUSH SDK documentation, two open-source ADMS servers and the HRMS source, and covered by
> 85 automated tests (protocol parsing, both upload styles, stamps, de-duplication, start date, large replays, Shift Type sync point, rounding, forwarding, shared machines).
> **Not yet run against a real bench and a real machine**, so expect to read **ADMS Bridge Log** on the first run.

## Requirements

- Frappe + **HRMS** v15 or v16 (Employee Checkin comes from HRMS).
- **Frappe Cloud:** custom apps need a **private bench** (a site on a plan of $25/month or more can be moved to one).
- A ZKTeco machine with **ADMS** and, because Frappe Cloud only serves HTTPS, the **HTTPS** option in *Cloud Server Settings*.
- The machine needs internet through its Ethernet port, and DNS if you enter a domain name.

## Install

**Frappe Cloud:** Bench Group → *Apps* → *Add App* → *Add from GitHub* → pick this repository and the branch matching your
bench (`version-15` or `version-16`) → *Deploy* → then *Site → Apps → Install App*.

**Self-hosted:**
```bash
bench get-app https://github.com/<you>/adms_bridge --branch version-16
bench --site your-site install-app adms_bridge
```

## Set up (do it in this order)

1. **Employee** → *Attendance Device ID* = the user ID shown on the machine, for **every** person who will punch
   (`007` and `7` count as the same). Only **Active** employees are matched.
2. **Shift Type** → *Determine Check-in and Check-out* = **Alternating entries as IN and OUT during the same shift**,
   *Enable Auto Attendance*, *Process Attendance After* = go-live date, a *Holiday List* (otherwise weekly offs can be marked Absent).
   Leave *Last Sync of Checkin* alone and keep HRMS's *Automatically update Last Sync of Checkin* **OFF**: this app keeps the time current (see below).
   Give every employee a **Shift Assignment** (or Default Shift),
   otherwise check-ins are saved but never become Attendance.
3. **Site time zone** (System Settings) = the time zone the machine's clock shows.
4. **ADMS Bridge Settings** → *Devices*: add the machine's **serial number** (machine: Menu → System Info → Device Info).
   Set **Import Punches From** to the go-live moment. Leave *Log Raw Requests* ticked for the first days.
5. **Last, on the machine:** Menu → COMM. → **Cloud Server Settings**
   - Server mode: **ADMS**, *Enable Domain Name* **ON**
   - *Server Address*: your site's domain only, e.g. `yourcompany.frappe.cloud` (no `https://`, no path)
   - *Server Port*: **443**, **HTTPS ON**

Check without the machine: `curl -i "https://yoursite.frappe.cloud/iclock/getrequest?SN=TEST"` should answer **403 UNKNOWN DEVICE**
(that means the app is live) and write a warning to **ADMS Bridge Log**.

## Forward a machine to another site (v0.6)

One site can host the `/iclock` endpoint for a machine that belongs to a **different** company or site, for example a site on a
shared bench where this app cannot be installed. In **ADMS Bridge Settings → Devices**, open that machine's row and fill
*Forward to another site*:

- **Forward To Site**: e.g. `https://other-company.frappe.cloud`
- **API Key / API Secret**: of a user on the other site that may **read Employee** and **create Employee Checkin** (nothing more).

From then on **every** punch of that machine is kept in **ADMS Bridge Forward Queue** (never as a check-in here) and sent to the other site
as an Employee Checkin, matched by **that** site's *Employee → Attendance Device ID*. Sending runs right after each upload and again every few minutes.

- Like a local import, each punch is tried **once**, right after the machine sends it; there is no 4-minute loop. If the other site is down or the key is wrong, the row stays *Failed* and nothing is lost; the failure is logged once (then only every 6 hours while it lasts) (v0.8).
- *Failed* and *Unmatched* punches (ID matches nobody there) are tried again **once a day** for 7 days, and **at once when ADMS Bridge Settings is saved** — so after fixing the key or adding the ID over there, just save the settings.
- **Pause Sending** on the machine row keeps queuing its punches but sends nothing until it is unticked — use it instead of breaking the key (v0.7.2).
- A punch already on the other site (same employee within *Ignore Repeat Punch Within*) is not sent twice.
- The API user on the other site also needs **Write on the permission level of Employee Checkin's *Time* field** (if that field is on level 1), otherwise Frappe silently saves "now" instead of the punch time. The app checks the saved time and writes a **TIME CHANGED** warning to ADMS Bridge Log if that happens (v0.7.1).
- *Import Punches From* and *Time Offset* apply; rounding rules do not (they belong to this site's Shift Types).
- A forwarding machine is left out of this site's Shift Type sync time, so it never holds this site's attendance back.

## Share one machine between two sites (v0.7)

When one machine is used by people of **both** sites (for example the Veneer department on this site and the factory on another),
fill *Forward to another site* on that machine's row as above and also tick **Only Forward Punches Nobody Here Matches**:

- A punch whose *Attendance Device ID* matches an **Active Employee on this site** becomes a check-in **here**, exactly as before
  (rounding rules apply).
- Every other punch goes to **ADMS Bridge Forward Queue** and on to the other site, matched there by its own *Attendance Device ID*.
- To move a person to the other site: clear the *Attendance Device ID* here (or set the Employee to *Left*) and put the same ID on
  their Employee over there. Their next punches go across by themselves.
- The machine still counts for this site's Shift Type sync time (it carries this site's people).
- **ADMS Bridge Log** shows per upload how many were created here and how many were forwarded.

Leave the box unticked to forward **every** punch of the machine (v0.6 behaviour).

## What it does with each request

| Machine calls | App does |
|---|---|
| `GET /iclock/cdata?options=all` (handshake) | replies with the options the machine expects, including the last `Stamp` it uploaded |
| `POST /iclock/cdata?table=ATTLOG` (newer firmware) or `...&Stamp=` without `table` (original protocol) | creates Employee Checkins; replies `OK` |
| other uploads (`OPERLOG`, `options`, photos) | replies `OK`, ignored |
| `GET /iclock/getrequest`, `/iclock/ping`, `/iclock/registry`, `/iclock/push`, `POST /iclock/devicecmd` | replies `OK` |
| anything from an unlisted serial number | refused (403) and logged once an hour |

- **No history flood.** The first time, a machine may re-send everything it stored. Punches before *Import Punches From* are skipped,
  and after each successful upload the app remembers the machine's `Stamp` and returns it at the next handshake so it resumes where it stopped.
- **Safe to re-send.** A punch within *Ignore Repeat Punch Within* (default 120 s) of an existing check-in is skipped. A whole batch needs
  only a fixed number of database queries, however large it is.
- **Errors make the machine retry.** If the database fails the request answers HTTP 500 and the machine re-sends later; nothing is lost.
- **Important:** punches whose user ID matches **no Active employee** are acknowledged (the machine considers them delivered) but **not saved**.
  They are listed in **ADMS Bridge Log**, so finish step 1 *before* switching the machine on.
- **Attendance is created by HRMS, not instantly.** HRMS only marks a shift after it has ended (plus the Shift Type's
  *Allow Check-out After Shift End Time*) and only if *Last Sync of Checkin* is later than that. HRMS leaves a Shift Type alone while that field is empty,
  and the official biometric tool refreshes it after every pull. With push there is no pull, so this app sets it on every Shift Type with Auto Attendance,
  from the time your machines were last heard from (about once a minute). With several machines the **oldest** one counts, so a silent or never-connected
  machine holds attendance back instead of marking its people absent (disable a machine you no longer use). HRMS runs the marking hourly, so expect Attendance
  roughly one to two hours after a shift ends. After a machine reconnects, the sync time is held back for 5 minutes so its backlog can arrive first.
  HRMS has its own *Automatically update Last Sync of Checkin* switch, which simply moves the time to the end of each shift whether or not the machine was online:
  a day with the machine offline would then be marked Absent for everyone. Use that switch **instead of** this feature only if you prefer simplicity
  (and then untick *Keep Shift Type Sync Time Current*); never both.
- **Rounding only where you ask for it, and only for the shift you name.** In *ADMS Bridge Settings > Round Punch Times* add a row per rule.
  Every row has a **Shift Type**: a punch is changed only if it falls inside the row's window **and** the employee is on that Shift Type
  (Shift Assignment or Default Shift, found the same way HRMS does it). Examples for Shift Type *Day*: *Round To* 08:00 with *Minutes Before* 15
  turns punches from 7:45 to 8:00 into exactly 8:00 (arriving early); *Minutes After* 5 pulls 8:00 to 8:05 back to 8:00 (grace); *Round To* 17:00 with
  *Minutes After* 30 stops late leavers from collecting extra time (do not use this if you pay overtime from the time card).
  Everything else is stored exactly as punched: a 9:30 punch, an 8:20 late arrival, and anyone on a shift that has no row. A row without a Shift Type applies to nobody.
  Rows work on clock time, the first matching row wins, windows may cross midnight (night shifts) and are limited to 180 minutes.
  The real punch time is always kept in *Employee Checkin > Original Punch Time*, and a re-sent punch is recognised by it, so rounding never causes duplicates.
  Two touches that round to the same time count once. The shift is only looked up for punches that are inside some row's window, so ordinary punches cost nothing extra.
- Break handling is not part of this app: use whatever your Shift Type provides (for example an unpaid-break setting) and it keeps working on the rounded times.
- IN/OUT is left blank by default so the Shift Type's *Alternating* setting decides; or choose *From device status*
  (0/4 = IN, 1/5 = OUT) together with *Strictly based on Log Type*.
- The machine's own clock is used as-is (use *Time Offset* only if it differs from the site time zone). The app never changes the machine's clock.

## Troubleshooting

| You see | Likely cause |
|---|---|
| Nothing in the log, `curl` above works | The machine cannot connect: DNS/Internet, wrong domain/port, or its HTTPS/TLS is not accepted. Use the machine's *Network Diagnosis*. |
| `Refused device with serial number ...` | Add that serial under ADMS Bridge Settings → Devices. |
| Handshake is logged but **no punches ever arrive** | Set *Handshake Upload Flag Style* to **Digits** (some firmware reads the upload flags as digits), punch again. |
| Only `registry` / `push` requests appear, nothing else | A newer protocol flow. Copy the raw log entries, they show exactly what is needed. |
| `... unmatched` warnings | Fill *Attendance Device ID* on those Employees (Active only). The listed punches must be entered by hand. |
| Check-ins exist but no Attendance | Wait for the shift to end plus the check-out allowance, and for the hourly run. Then check: Shift Type has *Enable Auto Attendance* and *Process Attendance After*; the Employee has a Shift Assignment (the Check-in shows its shift); *Last Sync of Checkin* is recent (if not, is the machine connected? see *Last Heard From* in ADMS Bridge Settings); the scheduler is running. |

## Security

ADMS has **no real authentication**: the serial number is the only identity. This app refuses unknown serial numbers and
only ever *creates* check-ins for existing Active employees, but treat the serial number as semi-secret. Switch *Log Raw
Requests* off once things work.

## Development

```bash
python -m pytest tests        # protocol + request-flow tests; no Frappe needed
```

MIT licensed.


## Add employees to the machine from the ERP (v0.9)

Tick **Push Employees to Machine** on the machine row in ADMS Bridge Settings. From then on, saving an
Employee that is Active and has an **Attendance Device ID** adds that user (ID + name) to the machine, or
renames them, within about a minute: the machine asks `/iclock/getrequest` every ~30 seconds and the
bridge answers with `C:<id>:DATA UPDATE USERINFO ...`. The machine's answer (`/iclock/devicecmd`) marks the
row in **ADMS Bridge Device Command** as *Done* or *Failed*; an unanswered command is resent (3 tries).

- Fingerprint / face still has to be enrolled once at the machine (Menu > User > Edit).
- **Also Remove Users From Machine** (off by default) removes the user when their ID is cleared or changed,
  they stop being Active, or the Employee is deleted. Removing deletes their fingerprints too, so leave it
  off on a machine shared with another site.
- First fill / re-sync: call `adms_bridge.adms.commands.push_all_employees` (System Manager), optionally
  with `serial_number`.


## Check the other site before forwarding (v0.10)

- **Test Connection To Other Site** (button on the machine row; save first) logs in to the other site with the saved
  key and checks, without creating anything: login, Read on Employee, Read on Employee Checkin with its Time, Create on
  Employee Checkin, and Write on the permission level of the Time field. Anything missing is named together with the
  exact permission to add on that site.
- **Retry Failed Punches For (Days)** (default 7): how long a failed / unmatched punch is retried once a day.
  0 = never on its own; it is still sent when the settings are saved.


## Let the other site add / remove its own people on a shared machine (v0.11)

On the machine row (which already has Forward To Site) tick **Accept Employees From Other Site**, and, if that site
may also remove users, **Other Site May Remove Users**. Then on the OTHER site add a **Webhook**:

- DocType `Employee`, event `on_update` (and a second one for `on_trash` with `"event": "on_trash"`)
- URL `https://<this site>/api/method/adms_bridge.adms.commands.remote_employee`, method POST, JSON
- Header `Authorization: token <api key>:<api secret>` of a user here with the role **ADMS Bridge Remote**
- Body:
  `{"site": "<other site url as in Forward To Site>", "employee": "{{ doc.name }}", "employee_name": "{{ doc.employee_name }}", "attendance_device_id": "{{ doc.attendance_device_id or '' }}", "status": "{{ doc.status }}", "event": "on_update"}`

Saving an Employee there then adds / renames / (if allowed) removes them on the machine within about a minute.
An ID that belongs to an Active employee of this site is never added or removed by the other site; that is logged
as a Warning instead.


## The other site's "Machine Command" doctype (v0.12)

If the other site keeps a **Machine Command** doctype (fields `employee`, `employee_name`, `device_pin`,
`action` = Add/Remove, `status` = Pending/Sent/Done/Failed, `device_sn`, `sent_on`, `done_on`, `result`), the bridge
takes its Pending rows and carries them out:

- When: on the machine's own poll, at most every **Check Other Site For Machine Commands Every (Minutes)** (default 10,
  0 = off), and at once when that site's Webhook (Machine Command, after_insert) POSTs to
  `/api/method/adms_bridge.adms.commands.pull_now` with `{"site": "<its url>"}` (user with role ADMS Bridge Remote).
  The webhook is only a trigger: the rows are always read from that site with the forwarding API key.
- Each row is taken once (remembered in ADMS Bridge Device Command), marked **Sent** there with the machine serial,
  then **Done** (result `OK`) or **Failed** (result `Return=<code>`) when the machine answers. An answer that could not be
  written back is retried on the next pull.
- Remove also sends `DATA DELETE FINGERTMP` / `DATA DELETE BIODATA` for the PIN; firmware that does not know them may refuse
  those quietly.
- An ID that belongs to an Active employee of this site is refused (row marked Failed with the reason).
- Needs **Accept Employees From Other Site** on the machine row and, on the other site, Read + Write on Machine Command for
  the forwarding API user.


## The machine follows the other site's employee list (v0.13)

With **Accept Employees From Other Site** ticked, the bridge no longer acts on what a webhook *says*; a webhook
(Employee save / delete, or Machine Command) is only a trigger. The bridge then reads the other site's Active employees
that have an Attendance Device ID and compares them with what it has already put on the machine:

- already there with the same name: nothing is sent (no doubles, however often it runs);
- new, or renamed: added / renamed;
- deleted, no longer Active, ID cleared or changed: removed, if **Other Site May Remove Users** is ticked.

The same comparison runs every **Check Other Site Every (Minutes)** as a safety net, so a missed webhook heals itself.
Guards: IDs of this site's Active employees are never touched; an empty answer from the other site removes nobody;
more removals at once than **Most Users Removed In One Sync** (default 5) removes nobody and logs a Warning; a user taken
off with a Machine Command stays off until a Machine Command adds them again; an ID the machine refuses 3 times in a row
is left alone; standing problems are logged once a day, not on every sync.
