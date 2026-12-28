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
