# The emorobots robot protocol, v1

This document is the contract between the PC and the robot. It is written for
the team building the real robot, and it stands alone: everything needed to
implement a conforming robot is here. You should not need to read the PC's
source, and you should not need to read `CLAUDE.md`, which is the PC's own
design document.

Where a rule below exists because of something that went wrong, the reason is
given. A rule with a reason survives a deadline; a bare rule does not.

The companion to this document is
[`notebooks/tutorial_sim_robot.ipynb`](../notebooks/tutorial_sim_robot.ipynb),
which runs a working robot — our simulator — so you can watch every rule here
in motion, and
[`scripts/conformance_robot.py`](../scripts/conformance_robot.py), which drives
any robot through the acceptance checklist and reports pass or fail per item.

---

## 1. The system, and where the robot sits in it

Two programs, two OS processes, one socket between them.

```
        +--------------------------------------+
        |  PC  (this repository)               |
        |                                      |
        |  - orchestrates the experiment       |
        |  - records EEG via LabRecorder       |
        |  - logs every event with timestamps  |
        |  - shows the researcher a live view  |
        +----------------+---------------------+
                         |
                         | TCP client  ---- connects outwards ---->
                         | newline-delimited JSON, UTF-8
                         | default 127.0.0.1:45123
                         |
        +----------------v---------------------+
        |  ROBOT  (yours)                      |
        |                                      |
        |  - TCP SERVER: listens and waits     |
        |  - presents stimuli to the subject   |
        |  - reports what it did, as events    |
        +--------------------------------------+

     Also running, but not your concern:
       LabRecorder (separate process, PC side only)
       the EEG amplifier's LSL stream (PC side only)
```

**The robot is the server. The PC is the client.** The robot listens; it never
connects outwards and never initiates an exchange. Everything it emits is a
consequence of a command it received or of a stimulus it is currently playing.

That direction is fixed. It is what lets the PC be started and restarted freely
during setup — which happens constantly, because the researcher is also fighting
with an EEG cap — without anybody touching the robot.

The robot is presentation only. It knows nothing about EEG, LSL, LabRecorder,
timestamps or recording. It receives commands and reports events.

### Who owns what

| Yours | Fixed by this contract |
|---|---|
| What a stimulus *is* and how it is presented | Message names and their exact spelling |
| How long each stimulus lasts | The envelope's shape and field names |
| Whether and when milestones occur, and what they are called | Who listens and who connects |
| Robot-side hardware, motion, speech, timing | The framing (one JSON object per line) |
| The `robot_id` you announce | The port (configurable, but on our side) |
| The `ERROR` codes you invent | `is_last` being the robot's decision to make |

On the PC side, [`config/transport.yaml`](../config/transport.yaml) is the only
file you should ever need us to change: it carries the host and port the runner
connects to.

---

## 2. Transport and framing

* **TCP.** Default `127.0.0.1:45123`. To run the two on separate machines, the
  robot must listen on `0.0.0.0` and the PC's `config/transport.yaml` gets the
  robot's address.
* **One JSON object per line.** UTF-8, terminated by `\n`. No embedded newline
  inside an object; we encode compactly, with no pretty-printing.
* **Nothing else on the socket.** No length prefix, no handshake bytes, no
  keep-alive frames of your own.

### Reading the stream correctly

This is the part that is easy to get subtly wrong, and the failure mode is a
corrupt event log rather than a crash.

1. **One `recv()` can return several complete lines.** Split on `\n` and process
   every line you got, not just the first.
2. **One `recv()` can return a partial line.** Buffer the tail and wait for the
   rest.
3. **When a connection drops, discard the partial line it left behind.** Never
   splice it onto the bytes of the next connection. Splicing can fabricate a
   line that parses cleanly and means something nobody sent, which is the worst
   possible outcome for a record that a study depends on.
4. **Bound the buffer.** A peer that never sends a newline must not be able to
   exhaust your memory. We discard at 1 MiB and resynchronise at the next
   newline.

### Connection lifecycle

* **The robot must be listening before the PC starts.** The runner gives up
  after `connect_timeout_s` (10 s by default) with a message telling the
  researcher to start the robot. This is one of only two hard timeouts in the
  whole system.
* **After that, the PC reconnects on its own, for its whole lifetime**, with
  exponential backoff up to 2 s. Restarting the robot mid-setup costs nothing.
* **Accept one client at a time, and let a new connection replace the current
  one.** A PC process killed without closing its socket leaves the robot holding
  a dead connection; if the robot refuses the new one, the researcher cannot
  restart their own runner. Log a warning on every replacement — two *live*
  clients would be a misconfiguration worth noticing.
* A dropped connection is not an error condition for the robot. Go back to
  listening.

---

## 3. The envelope

Every message in both directions has the same shape:

```json
{"v":1,"id":"a3f1c2de4b5a6789","kind":"command","name":"START_STIMULUS","sender":"pc","sender_time":1234.5678,"in_reply_to":null,"payload":{"trial_index":3}}
```

Formatted for reading (do **not** send it formatted like this):

```json
{
  "v": 1,
  "id": "a3f1c2de4b5a6789",
  "kind": "command",
  "name": "START_STIMULUS",
  "sender": "pc",
  "sender_time": 1234.5678,
  "in_reply_to": null,
  "payload": {"trial_index": 3}
}
```

| Field | Type | Meaning |
|---|---|---|
| `v` | int | Envelope version. Always `1`. |
| `id` | string | Unique for this message. We use a 32-character hex UUID; any unique string is fine. |
| `kind` | string | `"command"` or `"event"`. |
| `name` | string | The message name, from the tables below. Exact spelling, uppercase. |
| `sender` | string | `"pc"` or `"robot"`. |
| `sender_time` | number | Seconds on the sender's own clock. See §8 — we record it, we do not align to it. |
| `in_reply_to` | string or null | The `id` of the command this event answers, or `null`. |
| `payload` | object | Message-specific fields. `{}` when there are none, never `null`. |

All eight fields are required on every message. A line missing one, or not
parseable as a JSON object, is **dropped** by the receiver with a log line — it
is not a session-ending error, but it is invisible to the experiment, so do not
rely on it arriving.

**`kind` is directional.** The PC sends only `command`; the robot sends only
`event`. A robot that sends a `command` will get an `ERROR` back from our
simulator and will be logged as an unhandled arrival by the runner. There is no
case in this protocol where the robot commands the PC.

---

## 4. Commands — PC to robot

| Name | Payload | You must answer with |
|---|---|---|
| `HELLO` | `{"protocol_version": 1}` | `READY` |
| `SHOW_INSTRUCTION` | `{"instruction_id": "welcome_v1"}` | `INSTRUCTION_SHOWN` |
| `START_STIMULUS` | `{"trial_index": 0}` | `STIMULUS_STARTED` |
| `SHOW_BLANK` | `{}` | `BLANK_SHOWN` |
| `ABORT` | `{"reason": "researcher abort"}` | `ABORTED` |
| `PING` | `{"ping_id": "p1"}` | `PONG` |

Real lines, as they appear on the wire:

```json
{"v":1,"id":"9f1c...","kind":"command","name":"HELLO","sender":"pc","sender_time":91827.100,"in_reply_to":null,"payload":{"protocol_version":1}}
{"v":1,"id":"3ba7...","kind":"command","name":"SHOW_INSTRUCTION","sender":"pc","sender_time":91829.412,"in_reply_to":null,"payload":{"instruction_id":"welcome_v1"}}
{"v":1,"id":"c40e...","kind":"command","name":"START_STIMULUS","sender":"pc","sender_time":91836.005,"in_reply_to":null,"payload":{"trial_index":0}}
{"v":1,"id":"71d2...","kind":"command","name":"SHOW_BLANK","sender":"pc","sender_time":91844.870,"in_reply_to":null,"payload":{}}
{"v":1,"id":"e8b5...","kind":"command","name":"ABORT","sender":"pc","sender_time":91851.233,"in_reply_to":null,"payload":{"reason":"researcher abort"}}
{"v":1,"id":"05af...","kind":"command","name":"PING","sender":"pc","sender_time":91852.001,"in_reply_to":null,"payload":{"ping_id":"p1"}}
```

Notes on individual commands:

* **`instruction_id` is opaque to the PC.** It comes from the PC's configuration
  (`welcome_v1` today) and the PC never interprets it. You map it to whatever
  you display. Tell us the ids you support and we will put them in our config.
* **`trial_index` starts at 0 and increases by one per trial.** The PC does not
  send anything else about a trial: no duration, no content, no milestone plan.
  What trial 0 *is* belongs to you.
* **`PING` should be answered as cheaply as you can**, echoing `ping_id`. The PC
  uses the `PING`/`PONG` round trip as its link-latency measurement, and
  anything you spend thinking about it lands in that number and in the session
  metadata. A missed `PONG` never ends a session.

---

## 5. Events — robot to PC

| Name | Payload | When |
|---|---|---|
| `READY` | `{"protocol_version": 1, "robot_id": "sim-01"}` | Answering `HELLO` |
| `INSTRUCTION_SHOWN` | `{"instruction_id": "welcome_v1"}` | The instruction is actually on screen |
| `STIMULUS_STARTED` | `{"trial_index": 0}` | Presentation has begun |
| `STIMULUS_MILESTONE` | `{"trial_index": 0, "milestone_name": "gaze_shift"}` | Any point of interest during a stimulus. Optional, any count |
| `STIMULUS_ENDED` | `{"trial_index": 0, "is_last": false}` | Presentation is over |
| `BLANK_SHOWN` | `{}` | Answering `SHOW_BLANK` |
| `ABORTED` | `{"reason": "researcher abort"}` | Answering `ABORT`, in any state |
| `ERROR` | `{"code": "INVALID_STATE", "message": "..."}` | A command you cannot honour |
| `PONG` | `{"ping_id": "p1"}` | Answering `PING` |

Real lines:

```json
{"v":1,"id":"4d20...","kind":"event","name":"READY","sender":"robot","sender_time":91827.104,"in_reply_to":"9f1c...","payload":{"protocol_version":1,"robot_id":"sim-01"}}
{"v":1,"id":"b7e9...","kind":"event","name":"INSTRUCTION_SHOWN","sender":"robot","sender_time":91830.015,"in_reply_to":"3ba7...","payload":{"instruction_id":"welcome_v1"}}
{"v":1,"id":"6602...","kind":"event","name":"STIMULUS_STARTED","sender":"robot","sender_time":91836.008,"in_reply_to":"c40e...","payload":{"trial_index":0}}
{"v":1,"id":"1a4f...","kind":"event","name":"STIMULUS_MILESTONE","sender":"robot","sender_time":91838.520,"in_reply_to":null,"payload":{"trial_index":0,"milestone_name":"gaze_shift"}}
{"v":1,"id":"9c31...","kind":"event","name":"STIMULUS_ENDED","sender":"robot","sender_time":91842.011,"in_reply_to":null,"payload":{"trial_index":0,"is_last":false}}
{"v":1,"id":"2f88...","kind":"event","name":"ERROR","sender":"robot","sender_time":91843.700,"in_reply_to":"71d2...","payload":{"code":"INVALID_STATE","message":"SHOW_BLANK is not accepted while PLAYING"}}
```

### Reply correlation

**An event that answers a command carries that command's `id` in
`in_reply_to`.** That is `READY`, `INSTRUCTION_SHOWN`, `STIMULUS_STARTED`,
`BLANK_SHOWN`, `ABORTED`, `PONG`, and every `ERROR`.

**An event that answers nothing carries `in_reply_to: null`.** That is
`STIMULUS_MILESTONE` and `STIMULUS_ENDED`: they happen because time passed, not
because a command arrived. This is the case implementations usually get wrong —
`STIMULUS_ENDED` looks like it answers `START_STIMULUS`, but the two can be
seconds apart and the PC treats it as a spontaneous event.

Correlation is by `id`, never by name, order or time.

### `ERROR`

`code` is your own vocabulary. The PC logs the code and the message and
**never branches on either**, so you may invent whatever codes are useful to
you. Our simulator uses `INVALID_STATE`, `UNKNOWN_TRIAL`, `BAD_PAYLOAD`,
`UNKNOWN_COMMAND` and `UNEXPECTED_KIND`.

An `ERROR` changes nothing on the PC and nothing on the robot. It is a
diagnostic, and it must never be the robot's way of refusing to continue.

---

## 6. The handshake

The PC opens every session with `HELLO` and will not start until it gets
`READY`.

```
PC  --> HELLO   {"protocol_version": 1}
PC  <-- READY   {"protocol_version": 1, "robot_id": "your-robot"}
```

* **`READY` must carry `protocol_version`.** The PC checks it against its own
  and **refuses to start the session** on a mismatch, with a message naming both
  versions. This is deliberate: a version disagreement discovered mid-session
  costs a subject's recording, and a version disagreement discovered at startup
  costs a minute.
* **`robot_id`** is a free string identifying the robot. It goes into the
  session metadata. Make it specific enough to tell two robots apart.
* **The handshake has a hard timeout** — `handshake_timeout_s`, 10 s by default.
  Together with the connect timeout, these are the **only two timeouts in the
  system that can end a session**. Everything else is soft; see §8.
* **`HELLO` is valid in every state, at any time.** A second `HELLO` mid-session
  must be answered with `READY` again, and must not disturb anything.

Note that a message whose envelope `v` is not `1` is *not* rejected by the
decoder — it is recorded as an unknown message and ignored. The loud failure is
the `protocol_version` check on `READY`. If you ever ship a v2 envelope, the
handshake is where the two sides find out.

---

## 7. The robot state machine

Two states. This is a **requirement**, not a description of our simulator.

```
LISTENING
 |
 |-- SHOW_INSTRUCTION --> (take as long as you need) --> emit INSTRUCTION_SHOWN --> LISTENING
 |-- SHOW_BLANK       --> emit BLANK_SHOWN                                      --> LISTENING
 |-- START_STIMULUS   --> emit STIMULUS_STARTED                                 --> PLAYING
 |
PLAYING
 |-- milestone reached      --> emit STIMULUS_MILESTONE  --> stay in PLAYING
 |-- stimulus duration over --> emit STIMULUS_ENDED(is_last) --> LISTENING
 |
From ANY state, including PLAYING:
 |-- HELLO --> emit READY                                     --> stay
 |-- PING  --> emit PONG                                      --> stay
 |-- ABORT --> DISCARD the remaining schedule, emit ABORTED    --> LISTENING
 |-- any other command that is invalid here --> emit ERROR    --> stay, playback untouched
```

### The invariants your implementation must honour

These are the requirements. Each one exists because the alternative produced, or
would produce, a wrong recording rather than a visible failure.

**I1. `ABORT` is accepted in every state, and discards the remaining
schedule.**
Not only while playing. `ABORT` while `LISTENING` must still be answered with
`ABORTED`. And "discard" is not "pause": **no `STIMULUS_ENDED` may follow an
`ABORTED` for the aborted trial.** A `STIMULUS_ENDED` after an abort tells the
PC that a trial completed which the researcher actually stopped, and that lie
lands in the permanent event log.
The researcher aborts because something has gone wrong. A robot that ignores
`ABORT` in the state it happens to be in is broken in precisely the case the
abort exists for.

**I2. `ABORT` must be acknowledged within 50 ms.**
Which means: **never produce latency, or presentation timing, by sleeping in the
loop that has to notice `ABORT`.** A single `sleep(stimulus_duration)` is
disqualifying. Structure playback as short ticks checked against a schedule —
ours ticks every 20 ms — so an inbound `ABORT` interrupts the wait rather than
queueing behind it. If you simulate or shape link latency, do it by *queueing*
outbound events until they are due, never by blocking.

**I3. The robot is authoritative on `is_last`.**
`STIMULUS_ENDED` carries `"is_last": true` on the final trial and `false`
otherwise. The PC has its own expected trial count from its config; if the two
disagree, the PC **logs a `TRIAL_COUNT_MISMATCH` warning, follows you, and does
not abort.** Ending a session over a bookkeeping difference would cost the
recording for no gain.
`is_last` must be a JSON **boolean**. Not `"true"`, not `1`, not absent. A
non-boolean puts the PC on a different path where it falls back to its own
expected count and logs `IS_LAST_MALFORMED` — so a quoted boolean silently
transfers the decision from you to us.

**I4. `milestone_name` is an opaque string of your choosing.**
Any count on any trial, **including zero**, and including a different count on
every trial. The PC logs the name verbatim, never parses it, never validates it
against an expected set, never counts them, and never resets a timer with one.
Milestones change no PC state whatsoever.
The rule that matters to you: **the PC must never be able to rely on one
arriving.** If a trial emits no milestones, nothing on the PC notices or cares.
Do not feel obliged to emit them, and do not encode structured data in the name
expecting us to read it — tell us and we will log a payload field instead.

**I5. Send order must be monotonic.**
TCP does not reorder, so neither may you. If you are queueing outbound events —
for simulated latency, for a work queue, for anything — a delayed event must
hold up the ones behind it, exactly as a real link would. Emitting an ordering
that a real link is incapable of producing hardens the PC against a fiction, and
the PC's event log would record an order that never happened.

**I6. An unknown message name must not crash you.**
The PC may be newer than the robot, or the reverse. Precisely:
* A **structurally broken line** — not JSON, not an object, missing a required
  envelope field — is logged and **dropped**. Do not raise, do not close the
  connection, do not resynchronise by guessing.
* A **well-formed envelope with an unrecognised `name`, `kind`, or `v`** must
  never raise. Log it and carry on.
* Answering it with an `ERROR` is permitted and is what our simulator does
  (`code: "UNKNOWN_COMMAND"`). Silently ignoring it is also conforming, but the
  `ERROR` is more useful — silence is indistinguishable from a dropped packet.
Forward compatibility matters more than strictness here. Losing a whole session
to an unrecognised message would be much worse than logging it.

**I7. Echo the `trial_index` you were given.**
`STIMULUS_STARTED`, `STIMULUS_MILESTONE` and `STIMULUS_ENDED` all carry the
index of the trial they belong to, and it is the index the PC sent in
`START_STIMULUS`. A `START_STIMULUS` for an index you do not have is an `ERROR`,
not a crash and not a substitution.

**I8. A command that is invalid in your current state produces an `ERROR` and
changes nothing.**
Playback is untouched, the state does not change. In our simulator,
`SHOW_INSTRUCTION`, `SHOW_BLANK` and `START_STIMULUS` are all invalid while
`PLAYING`. `HELLO`, `PING` and `ABORT` are never invalid.

---

## 8. What happens on our side

You should know these so you do not design around guarantees we do not offer,
or spend effort providing guarantees we do not need.

**We timestamp your events on arrival. We do not trust your clock.**
Every inbound message is stamped with `pylsl.local_clock()` in the receiving
thread, before it is queued and long before the state machine looks at it. That
stamp is what goes into the event log and into the EEG marker stream, and it is
what any later analysis aligns on. Your `sender_time` is recorded alongside it,
as a diagnostic, and is never used for alignment — your clock and ours are not
in the same domain, and when the robot runs on another machine they are not even
close.
Two consequences for you: (a) you do not need to synchronise clocks with us, and
(b) **you cannot reduce our timestamp error by sending sooner-but-lying
timestamps.** What helps our numbers is emitting the event at the moment the
physical thing actually happened.

**Simultaneous events are normal and are not deduplicated.**
If you write several events in one go, they can land in one `recv()` on our
side and share a single arrival stamp. That is ordinary traffic. We never
deduplicate by timestamp and never sort by it — identity is the message `id`,
order is arrival order. So batching your writes is safe.

**Our EEG recording never stops because of a timeout.**
Each waiting state has a soft threshold. When it elapses we emit a warning to
the log and the marker stream, turn the researcher's status panel red, show the
elapsed time, and **keep waiting**. The state does not change, nothing is
retried, nothing is skipped, and the recording keeps running. The researcher
decides whether to abort.
This is why a slow robot is not an emergency: a stalled trial is recoverable in
analysis, a truncated recording is not. Do not build retry logic on our behalf,
and do not send a synthetic event to "unblock" us — a real event that arrives
late is far more useful than a fabricated one that arrives on time.

**Our abort does not wait for your `ABORTED`.**
When the researcher aborts, the PC sends `ABORT` and immediately stops the
recording, marks the session aborted and closes its files. It does not block on
your reply, does not hold a file open pending one, and has no state that only
your reply can leave. There are three ways a researcher triggers this — a double
`ESC`, Ctrl-C in the headless runner, and closing the window — and all three
behave identically.
Your `ABORTED` is still wanted: if it arrives after the session has closed, it
is recorded as a delayed confirmation with its own arrival timestamp. But its
absence is not a failure. A session aborted against a silent robot is complete,
not truncated.
So: send `ABORTED` promptly because it is useful, not because anything is
blocked on it.

**We log every unknown event and carry on.**
An event name we do not recognise is recorded as an unhandled arrival and
changes no state. You will not break a session by adding an event we have not
heard of — but we will not act on it either. Tell us before you rely on one.

---

## 9. Certifying your robot

Do not hand-check this list. Run:

```bash
python scripts/conformance_robot.py --host <your-robot> --port 45123
```

It connects as the PC does, exercises every invariant in §7, and prints pass or
fail per item with the reason. It requires no EEG hardware, no LabRecorder and
no LSL. Run it against our simulator first to see what a pass looks like, then
against your robot until it is green.

The checks, and what each proves:

| # | Check | Proves |
|---|---|---|
| 1 | `HELLO` answered by `READY` with matching `protocol_version` and a `robot_id` | §6 — the session can start |
| 2 | `READY` carries `in_reply_to` equal to the `HELLO` id | §5 — correlation |
| 3 | Full three-trial session: instruction, three stimuli, blanks between | §7 — the happy path end to end |
| 4 | Every `STIMULUS_*` echoes its `trial_index` | I7 |
| 5 | A trial that emits **zero** milestones is handled | I4 |
| 6 | A trial that emits **several** milestones is handled, names logged verbatim | I4 |
| 7 | `is_last` is a JSON boolean, `true` on the last trial only | I3 |
| 8 | `ABORT` mid-stimulus answered within 50 ms, and **no `STIMULUS_ENDED` follows** | I1, I2 |
| 9 | `ABORT` while idle answered with `ABORTED` | I1 |
| 10 | An unknown message name does not crash the robot; it stays responsive | I6 |
| 11 | A malformed line does not crash the robot; it stays responsive | I6 |
| 12 | An invalid command for the current state produces `ERROR` and does not change state | I8 |
| 13 | Event order is monotonic across a burst | I5 |
| 14 | The robot accepts a new connection after the old one is dropped | §2 |

The `is_last` disagreement case (I3) is a PC-side behaviour and is exercised in
the notebook rather than here: it needs a full session with a deliberately wrong
`expected_trial_count`, and what it proves is that *we* warn and continue.

---

## 10. Reference: field summary

Everything in one place, for implementing a decoder.

```
envelope   v            int, always 1
           id           string, unique per message
           kind         "command" (pc->robot) | "event" (robot->pc)
           name         see tables, exact uppercase spelling
           sender       "pc" | "robot"
           sender_time  number, seconds on the sender's own clock
           in_reply_to  string (the command's id) | null
           payload      object, {} when empty

commands   HELLO             {"protocol_version": int}
           SHOW_INSTRUCTION  {"instruction_id": string}
           START_STIMULUS    {"trial_index": int}
           SHOW_BLANK        {}
           ABORT             {"reason": string}
           PING              {"ping_id": string}

events     READY              {"protocol_version": int, "robot_id": string}
           INSTRUCTION_SHOWN  {"instruction_id": string}
           STIMULUS_STARTED   {"trial_index": int}
           STIMULUS_MILESTONE {"trial_index": int, "milestone_name": string}
           STIMULUS_ENDED     {"trial_index": int, "is_last": bool}
           BLANK_SHOWN        {}
           ABORTED            {"reason": string}
           ERROR              {"code": string, "message": string}
           PONG               {"ping_id": string}
```

Questions, or a change you need to this contract: raise it before you build
around it. The envelope is versioned precisely so that changing it is a
conversation and not a surprise.
