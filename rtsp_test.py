"""Kept for old habits: runs tools/rtsp_check.py (URL from the argument or FRAMEGUARD_RTSP_URL)."""

import sys

from tools.rtsp_check import main

if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
