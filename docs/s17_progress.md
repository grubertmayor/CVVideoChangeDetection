# S17: one chosen robot out of many — progress and numbers

Branch `feature/s17-robot-choice`, base `199c703`. Task: the robot is the device behind the typed address; a sysid never
decides which robot it is. Everything here was measured on virtual robots (Windows 11, 4 cores, Python 3.12). **No real
robot, relay or tunnel was used.**

## Choices made without asking (nobody answers during the run)

- (T0) The bench gives every robot its own address `127.A.B.N`; our side is `127.0.0.1` through `bind_host`. An exclusive
  bind on `0.0.0.0:P` and a board on `127.0.0.10:P` cannot live together (Windows errors 10013 / 10048 in either order),
  as the task expected.
- (A) The proof is an exact `ip:port`: another port of a proven address proves itself again.
- (A) A refusal («several robots behind the address») is final until the user connects again; nothing more is sent. Found
  only while the robot is already driven, it cuts nothing: ARM is refused, control goes on.
- (A) No command leaves before the robot is known. `command()` waits for the choice as long as its attempts would take.
- (A) Commands go to the typed address also when the robot answers from another one (that path is proven). A rival that
  writes to a last-sender relay loses it again with our next packet; before, control went to the answering address.
- (A) `udpin:HOST:PORT` (pymavlink's form): HOST is our own address, as before. `udp_listen HOST PORT`: HOST is the robot.
  With a loopback HOST the robot (a simulator) can only be on this PC, so it is taken as the robot's address.
- (A) A console tool without an address listens 3 s, names the robots (masked) and stops; with exactly one it asks «так»
  where somebody can type.

## T0. The bench `tools/sim/robot_net.py`

13 board kinds, light and full robots, noise, and the invariant counter «what did every other robot receive from us».

`master` (199c703) in this bench, all robots sysid 1, 1 s of sticks at 25 Hz (`python -m tools.sim.robot_net`):

| board | 0 others | 1 | 5 | 20 | to connect |
|---|---|---|---|---|---|
| waits for us (UDP) | right 25 / wrong 0 | 0 / 27 | 0 / 27 | 0 / 27 | 3.04 s alone |
| ArduPilot's UDP server | 25 / 0 | 0 / 27 | 0 / 27 | 0 / 27 | 3.02 s alone |
| answers from another address | **0** / 0 | 0 / 27 | 0 / 27 | 0 / 27 | 3.03 s alone |
| sends to the PC by itself | 25 / 0 | 25 / 0 | 25 / 0 | 0 / 27 | 0.71 s |
| the same, follows whoever writes | 25 / 0 | 25 / 0 | 0 / 27 | 0 / 27 | 0.71 s |
| two autopilots, one sysid, one address | 25 / **25** | 0 / 27 | 0 / 27 | 0 / 27 | 3.02 s |
| a neighbour on the next port of the address | 0 / **28** | 0 / 28 | 0 / 27 | 0 / 27 | 0.74 s |
| TCP server (one / several clients) | 25 / 0 | 24 / 0 | 25 / 0 | 25 / 0 | 0.03 s |

40 UDP cells: 786 packets to wrong robots. 8 TCP cells: 0. Where a robot that sends by itself was right, it was only
the first one heard.

## A. The link accepts only the chosen robot (UDP)

The rule is `robot/chosen_robot.py` (no sockets), the link uses it in `robot/link.py`, `robot/heard.py` names who is heard.
The same bench as above, 52 cells with an explicit type (the TCP listen and Auto cells follow in B and C):

| board | to connect (0, 1, 5, 20 others) | sticks to the right robot | packets to others |
|---|---|---|---|
| waits for us (UDP) | 0.83-1.00 s (master 3.04 s) | 25 / s | 0 |
| ArduPilot's UDP server | 0.85-0.99 s (master 3.02 s) | 25 / s | 0 |
| answers from another address | 0.86-0.99 s (master never) | 25 / s | 0 |
| sends to the PC by itself | 0.70-0.79 s | 25 / s | 0 |
| two autopilots, one sysid | refused («кілька роботів») | 0 | 0 |
| two autopilots, two sysids | refused, both named | 0 | 0 |
| a neighbour on the next port | 0.82-0.95 s | 25 / s | 0 |
| no TIMESYNC | 1.39-1.45 s | 25 / s | 0 |
| a companion answers TIMESYNC too | 0.83-1.02 s | 25 / s | 0 |
| TCP server (one / several clients) | 0.37-0.52 s (master 0.03 s) | 25 / s | 0 |

TCP takes 0.4-0.5 s longer than on `master`: the same check for a second robot behind the address runs there too.

The rule alone as it was at this item (the last rule: T1.8), simulated (loss 0-60 %, RTT 0.02-1.5 s, seeds from 5000): 5250 pairs of twins, 0 finally taken for one
robot (2 of them were refused 1.6 and 4.6 s after the choice); 5250 single robots, 0 refused by mistake. A single robot is
chosen in 0.86 s (median) without loss, 2.3 s at 20 % and 0.6 s RTT, 2.8 s at 40 %, 5.3 s at 60 % (70 % within 6 s).

Repaired on the way: after a TCP outage two side connections often come up within 20 ms, a one-client server drops the
first, and the link took that one: a third connection and a second without HEARTBEAT followed (1 of 9 on `master` too).
Now 9 of 9 returns take one connection.

Old tests changed because they demanded the old behaviour: see the list at the end.

## B. TCP listen

The sockets moved out of `robot/link.py` into `robot/transports.py`: `_TcpStream` is one connected TCP socket whoever opened
it (client, side connection, or one the robot dialled), so NODELAY, the 4 KB send buffer, droppable sticks, the hold and the
stale rules are the same code. `robot/search.py` looks for the robot before the link drives; Auto will use the same.

| robot that dials us | to connect (0, 1, 5, 20 others) | sticks to the right robot | packets to others |
|---|---|---|---|
| TCP listen | 0.71, 0.70, 0.68, 0.67 s | 25 / s | 0 |

Proven in `tests/test_s17_tcp_listen.py` (14 tests): 4 other dialers closed and counted, nothing sent to them; the robot closes (RST and
normally) and dials again; a connection the router forgot is replaced by the new one; a second live connection (a twin, or
another number) gets no stick; 7 s outage: no old command; 2 s outage: at most 15 old ones, then the newest; the port is
free at once after a disconnect, a cancel and an error.

Choices:
- After a refusal or a normal close the listening port stays open: it belongs to the link until «Відключити робота».
- Two live connections from one address: their clocks (TIMESYNC) tell whether they lead to one autopilot. Two clocks: ARM is
  refused, control of our robot goes on. A robot without TIMESYNC with two live connections: nobody can tell, ARM is refused too.
- A connection of the robot's address that says nothing useful waits; at most 4 at a time.

`test_journal.LossyRobotFlapTest` counts state changes at 35 % loss and fails at times when other tests load the PC (2 of 4);
alone or three at a time 6 of 6 on the old and on the new code.

## C. Auto

`transport 'auto'`: `robot/search.py` tries UDP (both ways, one socket), TCP client and TCP listen at once with one address and one
port; the first proven one wins, UDP is preferred for 1.5 s after a TCP hit. The method is then fixed until the link is closed.
`robot/autodetect.py` lost its own probes («first vehicle wins», «будь-яке джерело», port 14551): it runs the same search.

| board, type Auto, all sysid 1 | to connect (0, 1, 5, 20 others) | sticks to the right robot | packets to others |
|---|---|---|---|
| waits for us (UDP) | 0.93, 1.07, 0.88, 0.83 s | 25 / s | 0 |
| ArduPilot's UDP server | 1.02, 0.95, 0.92, 0.88 s | 25 / s | 0 |
| answers from another address | 0.97, 0.99, 0.99, 0.83 s | 25 / s | 0 |
| sends to the PC by itself | 1.27, 1.20, 1.11, 0.98 s | 25 / s | 0 |
| the same, follows whoever writes | 1.27, 1.28, 1.10, 0.92 s | 25 / s | 0 |
| TCP server for one client | 0.56, 0.52, 0.52, 0.51 s | 25 / s | 0 |
| TCP server for several | 0.55, 0.57, 0.51, 0.52 s | 25 / s | 0 |
| robot dials the PC (TCP) | 0.68, 0.67, 0.59, 0.57 s | 25 / s | 0 |
| two autopilots, two sysids / one sysid | refused | 0 | 0 |
| a neighbour on the next port | 0.93, 0.94, 0.98, 0.84 s | 25 / s | 0 |
| no TIMESYNC | 1.44, 1.45, 1.41, 1.44 s | 25 / s | 0 |
| a companion answers TIMESYNC too | 1.03, 0.99, 0.91, 0.89 s | 25 / s | 0 |

TCP is quicker than the 1.5 s of waiting for UDP because a closed UDP port answers with ICMP «port unreachable» on this PC; where a
firewall swallows it, a TCP robot takes about 2 s. Commands: 40 / s over UDP, 25 / s over TCP, also when Auto found the method.

Choices:
- A profile that never reached its robot: the search ends after 20 s. One that worked before: it goes on until «Відключити робота»
  (the robot may just be switched off), as before S17.
- Auto shows «UDP client» also for a robot that sends by itself: the link writes to it, too, and one name does not change from
  connect to connect.
- UDP and TCP of one address lead to two different clocks: two robots, refused. TCP that brought a robot gets 0.5 s to say so.
- Auto on a loopback address has no port of ours that the robot could dial, so TCP listen is left out there.
- A busy port in Auto is one of the reasons, not the end: the other ways go on. Who holds it is looked up aside (netstat takes time).
- Several robots with different numbers are refused only once each has sent a HEARTBEAT (at most 2 s), so both can be named.

## D. Known board, and what the program says

**Known board** (`robot/known_board.py`). What the teleop process learns about a profile's robot (board uid, sysid, type, method) is
one small file per profile, `robot_known/<profile id>.json`; cameras, layout and control values stay in `robot_profiles.json`, which only
the window writes. A profile has an id: renaming, cameras, notes and control values keep it, another type, IP or port gets a new one and
the old file is removed. Old profiles get a steady id from their content, nothing is written for it.

| what happens | result (tests/test_s17_board.py, simulated board) |
|---|---|
| first connection | stored without a question, ARM as before |
| the same board again | as before, no question |
| another board at the start | neutral, ARM refused, question with «Так, це мій робот»; confirmed: stored, ARM works |
| declined | stays refused; the next ARM of the operator brings the question back |
| another board after an outage in a session | neutral at once, ARM refused, question; the known board stays stored |
| known board does not answer | asked again every 2 s; after 10 s the question, once per session; a later answer closes it |
| robot without a uid | no block, no question |

Choices:
- COM port: no known board. It has no address that could lead to another robot, and it must stay as it was.
- A connection typed on the console (no profile) keeps the rules of S12 alone.
- After «Так» on another board ARM still waits until the configuration of that board is read: never the old wheels' channels.
- The question replaces any other open one; while it waits the robot gets neutral by the plan, not only by the question.

**Causes** (`robot/reasons.py`, one short sentence each, certain ones as facts, others with «Можливо»): the search, the check of the form and
the hints of the explicit types use the same sentences. New ones: TCP connected but silent, Windows firewall, antivirus. The firewall is
read once per failed search, in a thread, through PowerShell and `HNetCfg.FwPolicy2`: 2.1-2.9 s here, 5 s at most, never for an address
of this PC. The rule of a tunnel (Tailscale-In) counts for the tunnel's own address only. «Antivirus» appears only when nothing at all
arrived and the firewall is not the reason.

Cancelling: «Відключити» while the robot is looked for: 0.02-0.07 s for every type, also with an unknown name; with a name server that
takes 3 s: under 0.5 s (was 1.0 s for UDP and TCP client).

Tests: `tests.test_s17_board` 17, `tests.test_s17_reasons` 20, red before (no such modules; the hints without the causes; the slow stop).

## E. Profile: data, form, console

**Data** (`robot/robot_profiles.py`). `RobotProfile.type` is one of Auto, UDP client, UDP listen, TCP client, TCP listen, COM; a profile has the
robot's IP and one port. Old entries are converted while they are read, nothing is written for that:

| old entry | becomes |
|---|---|
| UDP, address, equal ports | Auto, method UDP client (tried alone for 4 s first) |
| UDP, address, two ports | UDP client, keeps the port of this PC until type or port change |
| UDP without an address | UDP listen, empty IP |
| TCP client, COM | the same |
| sysid | only `expected_sysid`: which one of several behind the address |
| loopback address | a free local port; the built-in `sim` is unchanged |

The first write keeps one copy `robot_profiles.json.before-s17`. The file keeps version 2 and the old keys; new keys: `type`, `method`, `this_pc_port`,
`id`, and `types` at the top. `tests.test_s17_profiles.OldProgramTest` runs the real program of `199c703` on a file the new one wrote: 15 profiles of
every kind come back with their cameras and notes. A profile of the type Auto is written as the transport that worked (TCP or UDP).

Choices:
- An old UDP profile with two different ports is UDP client, not Auto: Auto has one number for both sides, and UDP with these ports is what worked.
- A robot that only dials us (TCP listen) has no equal in the old program: it is written as TCP client with its address.
- `robot_profile add NAME HOST PORT` saves the type Auto at once and searches nothing. `robot_profile detect` looks now: an Auto profile remembers the way,
  an explicit type is replaced only after «так», as before.
- `id` never leaves this PC: it is not in an exported file.
- An old profile named `auto` or `tcp_listen` (words that are types now) still loads and connects; a new one cannot get such a name.

**Form** (`ui/connection_dialog.py`): name, type, IP, port, note, cameras. The check runs in a thread of its own, stops in under 0.5 s, sends HEARTBEATs and
numbers only (the simulated robot counted nothing else). For COM it is off: «Визначити підключення знову» does it as before.

Tests: `tests.test_s17_profiles` 21, `tests.test_s17_form` 14, red before. Not mine: `test_ui_e2e_s10.FirstRobotEndToEndTest` wants 150 recorded video frames in 20 s;
on this PC, busy with other programs, `master` itself gave 35 in one run and passed in another; the new code gave 37 to 98.

## F. Window «Показати роботів»

`robot/robot_list.py` is the thread behind the list: the same search as Auto (`RobotSearch`), told to listen on and to connect nobody. `ui/robot_list.py`
is the window. It holds the port only while it is open.

- A row comes with the first HEARTBEAT and goes 5 s after the last one. New rows go to the end; nothing is sorted again, so the row under the mouse stays.
- «Уже в профілі» goes by the board uid, else by the address («інша плата» when the address is known and the board is not).
- The uid is asked twice at most, only from a robot in DISARM, and nothing else is sent to anybody in the list (counted by the bench).
- A robot that dials in by TCP is a row too when the type is TCP listen or Auto.

Choices:
- A profile of a listen type without an address opens the list at once and saves the picked IP: with these types there is nothing else to wait for.
- The list opens by itself after 6 s of silence (the time of Auto for its own search); the typed address is asked on for 14 s behind the open
  list, and when it answers it is taken, unless a row was picked.
- With several robots behind one address the list shows them with their numbers; the picked number is kept as `expected_sysid` of this profile.
- While a robot is connected the list stays closed. After a robot that was in ARM fell silent it never opens by itself; the button asks first whether
  that robot is really off or in DISARM.

Tests: `tests.test_s17_list` 35, red before (no such modules). The window with a real control process: section T1.

## G. Journal, docs, rules

A connection now leaves these lines (masked): the type and the way that was found («Відповідає введена адреса (Auto → UDP client)», «Відповідає інша
адреса, перевірено», «Вибрано зі списку»), how many other robots are heard, every cause of D once, also one that is found out later (the firewall takes
2-3 s), and a changed board. Tests: `tests.test_s17_journal` 3, red before (a later cause was lost, Auto was not named).

`docs/ui_guide.md`, `robot_params.md`, `robot_sim.md`, `weak_link_setup.md` describe the types, the list, the errors and several robots; `AGENTS.md` has
the map and the rules.

## T1. The campaign

The connection code changed three more times while the campaign ran (`5396e32`, `7e45cef`, `79dfabb`), so what decides about safety was run again on the last
of them. The commit is named where a number is from an older one. Virtual robots, 4 cores, 4 runs at a time.

**Commands to a wrong robot in every run since `5396e32`: 0.** The first run of the campaign (on `acc18f8`) did not have that result, see 4.

### 1. Matrix

104 cells (13 board kinds, Auto and the matching type, 0 / 1 / 5 / 20 others with the same sysid): packets to wrong robots **0**
(`master`, 40 UDP cells: 786). The chosen robot got 24-26 sticks a second in every cell where there is one robot; the 16 cells with
two autopilots behind one address were refused with their reason.

| way | to connect, all cells | limit |
|---|---|---|
| UDP | 0.71-1.45 s (`master` 0.71 s where the robot sends by itself, else 3.0 s) | 1.5 s |
| TCP client / TCP listen | 0.52-0.91 s (`master` 0.03 s, client only) | 2.5 s |

### 2. Bad link

One robot behind a lossy relay, 24 seeds per cell, the same seeds for `199c703` and now (`79dfabb`), a TCP connection gives up after 60 s.
**First connect, s, median / p90:**

| loss, RTT | UDP before | UDP now | TCP before | TCP now |
|---|---|---|---|---|
| 20 %, 0.1 s | 0.16 / 0.66 | 1.47 / 1.88 | 1.08 / 1.39 | 1.53 / 2.12 |
| 20 %, 0.6 s | 0.66 / 1.13 | 2.28 / 2.45 | 1.82 / 3.43 | 2.77 / 3.82 |
| 40 %, 0.6 s | 1.12 / 2.14 | 3.67 / 4.80 | 2.32 / 7.17 | 3.59 / 10.69 |
| 60 %, 0.6 s | 3.10 / 5.20 | 8.83 / 11.19 | 7.38 / 14.81 | 7.45 / 20.82 |
| 60 %, 1.5 s | 3.88 / 6.13 | 10.46 / 11.45 | 9.86 / 27.95 | 15.07 / 24.70 |

| of 24 connected within 6 / 20 / 60 s | UDP before | UDP now | TCP before | TCP now |
|---|---|---|---|---|
| 20 %, 0.1 s | 24 / 24 / 24 | 24 / 24 / 24 | 24 / 24 / 24 | 24 / 24 / 24 |
| 20 %, 0.6 s | 24 / 24 / 24 | 24 / 24 / 24 | 24 / 24 / 24 | 24 / 24 / 24 |
| 40 %, 0.6 s | 24 / 24 / 24 | 22 / 24 / 24 | 19 / 24 / 24 | 18 / 24 / 24 |
| 60 %, 0.6 s | 22 / 24 / 24 | 2 / 23 / 24 | 11 / 23 / 24 | 11 / 21 / 24 |
| 60 %, 1.5 s | 21 / 24 / 24 | 0 / 24 / 24 | 9 / 19 / 24 | 8 / 17 / 24 |

The first connect over a lossy link became slower, and that is a choice, not an accident: `master` took the first HEARTBEAT, whoever sent it.
Now a second robot behind the address has to be next to impossible (one in a million), and at 60 % loss that takes many answers.
The rule before the last one (3 in 10 000) was quicker (5.3 s at 60 %) and let 10 of 6300 twins through for 0.3-9.7 s.

**Back after a cut, UDP** (cuts of 1, 5, 15, 60 s, 2 seeds, `5396e32`): 0.05-0.94 s before, 0.05-1.06 s now, the same number of sticks in the 25 s after it.

**Back after a cut, TCP** (cuts of 1, 5, 15, 60 s, 10 seeds, 5 links, 200 runs each, `5396e32`), s until the first stick:

| cut | median / p90, before | now |
|---|---|---|
| 1 s | 1.38 / 7.58 | 1.32 / 6.32 |
| 5 s | 2.29 / 10.74 | 2.29 / 9.67 |
| 15 s | 3.40 / 8.01 | 2.64 / 6.31 |
| 60 s | 1.42 / 6.38 | 1.18 / 7.99 |
| all | 1.98 / 8.01 | 1.91 / 7.23 |

The first run of this measurement looked like a loss: after 15 s cuts 30 of 50 were back within 25 s, 38 of 50 before. It was the bench. Its older TCP
model has one retransmission timer for the whole relay, so a new connection inherited the back-off of the dead one; a real TCP connection starts with a
timer of its own. With that timer logged, the first stick came within 0.14 s of the moment the model let anything through, for the old and the new code
alike. The table is from a relay with a timer per connection. The still older bench could not cut TCP at all (no end for a cut without a planned length).

**What the user sees meanwhile: a fault the campaign had missed** (`7e45cef`, `ae6fd17`). While the check went on, the messages of the robot did not count.
At 60 % loss the check takes 9-13 s, but after 5-6 s the hint said «no robot», the window disconnected and opened the list (a new profile) or said «Робот
мовчить», Auto ended after 20 s, a good TCP connection was closed as stale and the check began again, the check in the form said «no HEARTBEAT». The campaign
measured the link alone and not the window. Now a robot that is heard is never called missing, and the hint says that it is heard and being checked:

| 60 % loss | before the repair | now |
|---|---|---|
| UDP, 48 connects: the window would have given up a robot that answers | 48 | **0** |
| UDP, connected in (median) | 9.5-11.0 s | 9.2-10.5 s |
| TCP, RTT 0.6 s, 48 connects: within 20 s (`master` 43) | 40 | 45 |
| TCP, RTT 1.5 s, 48 connects: within 20 s / 60 s (`master` 39 / 48) | 28 / 44 | 36 / 46 |

The real window with the real control process over such a link is a test now (`test_s17_window.LossyLinkTest`, red on `5396e32`).

### 3. Switching between profiles

200 switches (`ae6fd17`): 0 failed, no socket, thread or process left over, handles 219 after 20 switches and 220 at the end; connected in 0.70 s (median), 4.97 s at
most (a robot that dials us waits for its own next try).

### 4. Random sequences: the hole they found

First run, `acc18f8`, 1000 sequences: **92 failed**. 89 were the bench: the allowed question of the open list for the board uid was counted as a command.
**Three (seeds 364, 716, 875) were real**: two robots on two ports of one address with one number; the chosen one fell silent within a second
after the choice, and after LOST the link went over to the neighbour and drove it. Three fixed tests came out of it (`test_s17_link.OutageTest`),
the neighbour got sticks in 3 of 3 runs before the repair. The rule now:

- a port of the address that was heard before the choice is another robot, for good;
- a port first heard during an outage proves itself by the board uid or by its clock: it runs on (a new source port of our robot), or it was
  switched on after our robot's last packet (a restart). Else nothing but these two questions goes there.

After the repair, four times 1000 sequences with 30 515 events, **0 failed**: seeds 1-1000 and 5001-6000 on `5396e32`, 8001-9000 on `ae6fd17`, 10001-11000 on `79dfabb`.
The 92 seeds again on each of the three: 0 failed.

| sticks at the robot again after | n | median | p95 | max |
|---|---|---|---|---|
| connecting | 8916 | 1.18 s | 1.55 s | 5.71 s |
| a cut of 0.3-4 s | 1693 | 0.10 s | 0.14 s | 0.16 s |
| a dropped TCP connection | 436 | 0.19 s | 1.05 s | 4.86 s |
| a restart of the board | 1625 | 0.12 s | 2.39 s | 4.45 s |

This is the third stick, not the first, with four sequences at a time. All 123 connects over 2.5 s in the first 2000 were robots that dial us and wait for their own next try. The
others: UDP at most 1.75 s, TCP client at most 1.15 s.

One run of the first 276 ended with `PermissionError 10013` on a socket of the bench; it did not come back in 40 repeats, or in any later run. The cause is not known.

### 5. Broken packets while driving

600 s (`5396e32`): 120 021 broken, doubled and cut packets (200 a second) beside 15 003 sticks. Always CONNECTED, no exception, no error in the log, no lost
period, the senders got nothing (the same with 29 999 packets at 50 a second):

| period of the sticks | median | p95 | p99.9 | max |
|---|---|---|---|---|
| quiet | 44.0 ms | 49.5 | 54.6 | 56.2 |
| broken packets | 43.3 ms | 50.2 | 56.3 | 70.1 |

### 6. Load

Three rounds on `79dfabb`, old and new in turn, robots sending 50 messages a second each, 25 sticks a second, 30 s:

| | `199c703` | now |
|---|---|---|
| nobody else: period p95 | 49.3 / 49.1 / 49.8 ms | 50.6 / 50.2 / 49.6 ms |
| nobody else: CPU of the process (one core = 100 %) | 8.2 / 9.6 / 11.9 % | 11.0 / 14.1 / 8.9 % |
| 20 others, one sysid: period p95 | **no stick reached the chosen robot** | 49.1 / 49.2 / 48.9 ms |
| 20 others: CPU | 27.4 / 23.1 / 21.7 % | 18.4 / 25.4 / 14.6 % |
| 20 others: packets they got from us | 853 / 853 / 853 | 0 / 0 / 0 |

750 sticks of 750 in every round of both where the robot was reached. The CPU goes up and down with the other programs of the PC, so only runs in turn compare.

A process that is busy itself (one Python thread that never waits, 25 a second wanted, `test_win_timer`), 5 pairs in turn: `master` 24.5 / 24.2 / 24.0 / 22.9 / 24.0,
now 24.5 / 24.0 / 23.0 / 24.4 / 24.2 sticks a second. Before `79dfabb` it was 20.6-22.6: see the review table.


### 7. The real window

`tests/test_s17_window.py` (10 tests): the real window offscreen with the real control process and scripted sticks: ride, list, wrong pick, errors, closing, a link that loses 60 %.
18 pictures at 1280 px in `screenshots/s17/` (not in git), looked at one by one: no cut text.

### 8. Real autopilot code: three ArduPilot Rover (SITL), all sysid 1 — what it changed

`tools/sim/sitl_net.py`: `ArduRover.elf` three times, each behind its own board (waits for UDP; sends by itself; TCP server), five virtual robots beside
them. The first runs refused a single good rover as «two robots with one number». The clock of SITL on a busy PC stops and catches up (measured on three
rovers, 584 answers: offsets spread by 117-197 ms), the rule allowed 1 ms. A real board has an even clock, but a good robot must never be refused:

- Clocks nearer than 0.5 s are no longer a proof of two robots. That alone would have let twins through that were switched on together, so two other
  signs were added: an answer cannot carry a clock that went on longer than the request was under way, and the packet number of one autopilot never goes
  back while its clock goes on.
- The second sign closed an older hole as well. Twins whose clocks differ by 0.02-0.5 s, simulated network, taken for one robot and never noticed:

| loss, RTT | rule of item A | clocks tolerated only | now |
|---|---|---|---|
| 0 %, 0.02 s | 0 of 60 | 21 of 60 | 0 of 900 |
| 5 %, 0.1 s | 2 of 60 | 21 of 60 | 0 of 900 |
| 20 %, 0.6 s | 21 of 60 | 21 of 60 | 0 of 900 |
| 60 %, 0.6 s | 21 of 60 | 21 of 60 | 0 of 900 |
| 60 %, 1.5 s | 21 of 60 | 21 of 60 | 0 of 900 |

The last rule (`acc18f8`, `5396e32`) in all, two sets of new seeds: 12 600 pairs of twins, **0** taken for one robot, also not for a moment; 6300 single robots, 0 refused.
A single robot is chosen in 0.97 s (median) without loss, 1.2 s at 5 %, 2.6 s at 20 %, 3.8 s at 40 %, 8.5-9.2 s at 60 %, 20.0 s at most.

The rides (type Auto, the real `TeleopTool` with a scripted TX12: connect, ARM, half throttle for 4 s, DISARM), on `79dfabb`:

| the chosen rover | way found | connected in | wheels | speed | the two other rovers and five virtual robots got |
|---|---|---|---|---|---|
| 5, waits for UDP | UDP client | 1.19 s | 220 us | 1.79 m/s | nothing, never armed, outputs still |
| 6, sends by itself | UDP client | 1.40 s | 220 us | 1.79 m/s | nothing, never armed, outputs still |
| 7, TCP server | TCP client | 0.94 s | 220 us | 1.79 m/s | nothing, never armed, outputs still |

The same three rides passed on `5396e32` and `ae6fd17`, and 24 connects of 24 before the last rules. TIMESYNC of ArduPilot 4.7.3 returns our number.

### 9. Regression

Full suite on `ae6fd17`, every module in a process of its own, two at a time: 269 modules, 2970 tests, 45 min. 266 modules ended with exit code 0, three did not:

| red | cause | after |
|---|---|---|
| `test_ui_ukrainian` | the word «Auto» in a tooltip | `f8aab3e`, green |
| `test_win_timer.RateUnderLoadTest` | ours: a received packet waited for a send | `79dfabb`, green (24.5/s) |
| `test_teleop_e2e.RateTest.test_25_hz_with_cpu_load_processes` | this PC: 40/s wanted with four processes that load every core | **still red, on `199c703` too** |

The last one, `master` and now in turn, 9 pairs: `master` 33.6-35.3/s, now 34.2-35.4/s, red every time on both. S14 had 34.3-35.8 and S15 32.9 / 39.6 / 40.0 on this PC. The
test was not changed.

After the two repairs the 135 modules that touch the robot connection or the window ran again on `79dfabb` (37 min): 133 with exit code 0. Red were the rate test above
and `test_fake_robot.JitteredLinkTest` (1.15 % loss, limit 1 %), which was green in the full suite. That one is red by chance: a packet that was overtaken counts as lost until
it comes, and the test looks at one moment. 400 runs each: `master` 25 red, now 12; no packet stayed counted as lost in 60 runs of 60.

No detector and no video module is in the diff; `app.py` is unchanged.

## The review and what it changed

One `code-review` run over the whole diff (12 findings, all repaired, commits `f110ecf` to `14ff779`), then the campaign and the full suite. What a user would have met:

| found | before | now |
|---|---|---|
| TCP: a spare connection of the same outage counted as a live robot | LOST after 4.07 s | under 3.6 s in the test (the rule is 3 s) |
| the HEARTBEAT that chose the robot was counted twice | «loss» 37.5 % on a clean link | under 2 % |
| a second robot noticed while driving | the link stopped following the changed address of ours | it follows |
| S (stand test) and P (parameters) on a board that is not confirmed | allowed | refused like ARM |
| settings read under the remembered board, another one answers | ARM refused for ever | read again |
| the list for several robots | asked for while the port was still held, never opened | opens when the control process has gone |
| robots behind a TCP server, or a server that forgets silent clients | missing in the list | listed |
| a firewall rule for a program in a folder with Cyrillic letters | never found | found |
| `--copy-from` of a profile | the first robot heard | the number the profile knows |
| twins switched on together, lossy link | 10 of 6300 driven for 0.3-9.7 s | 0 of 6300 (`acc18f8`) |
| a neighbour on the next port, ours falls silent right after the choice | driven after LOST | never (`5396e32`) |
| 60 % loss: a robot that is heard while the check still runs | «Робот мовчить» or the list after 6 s | the window waits and says so (`7e45cef`) |
| UDP client and UDP listen: every received packet waited for a send | 20.6-22.6 sticks/s in a busy process | 23.0-24.5, `master` 22.9-24.6 (`79dfabb`) |

## Known limits

- **First connect over a lossy link is slower than on `master`** (table T1.2): at 60 % loss 9-10 s instead of 3-4 s over UDP, at 20 % 1.5-2.3 s instead of 0.2-0.7 s. Over TCP the median is
  up to 1.3 s later, at 60 % loss with an RTT of 1.5 s 5 s; there 2 of 48 connects of another run needed more than 60 s (`master` 0 of 48). After the
  first connect nothing is slower.
- Two robots behind one address with one sysid that both answer no TIMESYNC (ArduPilot does answer, seen on SITL 4.7.3) and whose packet numbers lie near each other:
  told apart 8-12 s after the choice, not before it.
- A neighbour on another port of the address that was never heard while our robot spoke, where neither side has a board uid or TIMESYNC: only the rule of
  S11 is left (after LOST, a new session in DISARM, ARM by the operator). The same for a neighbour that is switched on after our robot fell silent
  while the board uid of ours is not known yet: by its clock it looks like our robot after a restart.
- A neighbour first heard in the last second before an outage or during it may get our two questions (board uid, TIMESYNC). Never a command.
- A simulator (SITL) on a PC too busy to keep its clock, behind a network that doubles every packet: a good robot is refused at times (115 of 450
  simulated). A real board has an even clock: 0 of 3150.
- One `PermissionError 10013` of a bench socket, not explained (T1.4).

## Old tests that were changed, and why

| test | why |
|---|---|
| test_robot_link `test_connection_strings` | `udpin:` / `udp:PORT` is now the type UDP listen with its port |
| test_robot_link `test_loss_window_resets_after_reconnect` | first connect wait 3 -> 8 s: at 30 % loss the choice needs a few answers, not the first HEARTBEAT |
| test_link_sources `test_reason_source_and_journal` | HOST is the robot's address, no longer our own bind address |
| test_udp_frames_s11 `receive` | the link needs the robot's address |
| test_udp_s11 `test_source_and_lost_routing` | «first vehicle wins»: no command before the choice; another port of the typed address only after the typed one stayed silent |
| test_bad_frame `test_journal_once_and_the_link_stays` | the second program must be behind the robot's address, others are not heard at all |
| test_udp_relay_s11 `test_direct_control_and_recovery` | control went to the answering address, now to the typed one; so no LOST and no recovery |
| test_autodetect_s9 `test_udp_listen_with_an_address_not_on_this_pc...` | our own address is written `udpin:`, `udp_listen HOST` is the robot |
| test_robot_profiles `test_add_list_show_rename_remove` | the list shows `udp_listen — 14550` (new form) |
| test_command_age `test_full_socket` | no stick leaves before a robot is heard: the peer sends HEARTBEATs first; the link's own TIMESYNC is left out of the last-message check |
| test_sim_smoke, test_sim_smoke_start | the robot pushed to 14550 to get around the old silent 3 s; a simulator on this PC now gets a free local port |
| test_dscp_c5 | the socket class lost its `listen` argument |
| test_udp_profiles_s11 `test_forms`, `test_numeric_profile_is_not_a_port_probe` | the new forms: `udp_client` uses one number for both ports, a listen type keeps its port; a connection without an address is no longer handed to a tool |
| test_autodetect_s9 `test_robot_pushing_from_another_address` | «будь-яке джерело»: who only writes to our port has proven nothing; now it must not be taken |
| test_autodetect_s9 `test_existing_stream_prevents_active_probe` | «the first stream heard wins»; now the typed port goes before another sender of that address |
| test_autodetect_s9 `test_two_vehicles_ask_which`, `test_foreign_gcs...` | they pushed from another address than typed; now from the typed one |
| test_autodetect_s9 `test_busy_port_is_reported`, `test_nothing_found...`, `test_resolve_raw...` | the list of extra listen ports is gone; the port under test is given as our port |
| test_udp_detect_s11 `test_slow_server` | our port is the robot's number, not always 14550; no 3 s of silence before the first question |
| test_udp_detect_s11 `test_ports_and_default` | a port alone picks nobody, it names who is heard |
| test_udp_detect_s11 `test_udp_wins_even_with_early_tcp` | two simulators posed as one robot reachable both ways: now with one clock; TCP gets 1.5 s for its HEARTBEAT (one a second), before 0 s: a race on the old code too (2-3 of 25) |
| test_udp_detect_s11 `test_busy_local...`, test_udp_frames_s11, test_udp_relay_s11 | the extra listen ports are gone |
| test_privacy `test_detect_registers_listen_ports_before_progress` | the same; our own port is still masked before the first message |
| test_robot_link `test_defaults` | `auto` was the example of an unknown type |
| test_robot_profiles `test_name_resolves...`, `test_teleop_mav_probe_robot_setup` | «sysid chooses»: the sysid of a profile is now only the expected one |
| test_autodetect_s9 `test_add_by_host_port_saves_the_detected_connection` | HOST PORT is the type Auto, saved without a search |
| test_ui_robot_pages `test_only_selected_fields_and_explicit_forms`, `test_create_profile...`, `test_edit_profile...` | the old form (two UDP ports, sysid) |
| test_s16_eyes `test_the_connection_dialog`, test_ui_e2e_s10 step 1 | the names of the old form's fields |
