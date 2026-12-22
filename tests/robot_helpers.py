"""Test helpers for the robot tools: an in-process fake_robot and a GCS link."""
import math

from tools.gcs_link import GcsLink as Gcs  # noqa: F401  (the tests' GCS side of the link)


def start_robot(*extra_args, listen='udp:127.0.0.1:0'):
    """A FakeRobot on a free local port, running in a background thread; stop() it after use."""
    from tools import fake_robot
    args = fake_robot.parse_args(['--quiet'] + (['--listen', listen] if listen else []) + list(extra_args))
    robot = fake_robot.FakeRobot(args)
    robot.start()
    return robot


def speed_of(local_position):
    return math.hypot(local_position.vx, local_position.vy)
