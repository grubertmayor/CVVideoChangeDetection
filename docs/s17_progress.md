# S17: one chosen robot out of many — progress and numbers

Branch `feature/s17-robot-choice`, base `199c703`. Task: the robot is the device behind the typed address; a sysid never
decides which robot it is. Everything here was measured on virtual robots (Windows 11, 4 cores, Python 3.12). **No real
robot, relay or tunnel was used.**

## Choices made without asking (nobody answers during the run)

- (T0) The bench gives every robot its own address `127.A.B.N`; our side is `127.0.0.1` through `bind_host`. An exclusive
  bind on `0.0.0.0:P` and a board on `127.0.0.10:P` cannot live together (Windows errors 10013 / 10048 in either order),
  as the task expected.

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
