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

The rule alone, simulated (loss 0-60 %, RTT 0.02-1.5 s, seeds from 5000): 5250 pairs of twins, 0 finally taken for one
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

Tests: `tests.test_s17_list` 30, red before (no such modules). The window with a real control process: section T1.

## G. Journal, docs, rules

A connection now leaves these lines (masked): the type and the way that was found («Відповідає введена адреса (Auto → UDP client)», «Відповідає інша
адреса, перевірено», «Вибрано зі списку»), how many other robots are heard, every cause of D once, also one that is found out later (the firewall takes
2-3 s), and a changed board. Tests: `tests.test_s17_journal` 3, red before (a later cause was lost, Auto was not named).

`docs/ui_guide.md`, `robot_params.md`, `robot_sim.md`, `weak_link_setup.md` describe the types, the list, the errors and several robots; `AGENTS.md` has
the map and the rules.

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
| test_udp_detect_s11 `test_udp_wins_even_with_early_tcp` | two simulators posed as one robot reachable both ways: now with one clock |
| test_udp_detect_s11 `test_busy_local...`, test_udp_frames_s11, test_udp_relay_s11 | the extra listen ports are gone |
| test_privacy `test_detect_registers_listen_ports_before_progress` | the same; our own port is still masked before the first message |
| test_robot_link `test_defaults` | `auto` was the example of an unknown type |
| test_robot_profiles `test_name_resolves...`, `test_teleop_mav_probe_robot_setup` | «sysid chooses»: the sysid of a profile is now only the expected one |
| test_autodetect_s9 `test_add_by_host_port_saves_the_detected_connection` | HOST PORT is the type Auto, saved without a search |
| test_ui_robot_pages `test_only_selected_fields_and_explicit_forms`, `test_create_profile...`, `test_edit_profile...` | the old form (two UDP ports, sysid) |
| test_s16_eyes `test_the_connection_dialog`, test_ui_e2e_s10 step 1 | the names of the old form's fields |
