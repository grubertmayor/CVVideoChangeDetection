r"""Generate assets/alarm.wav: our own loud alarm (no downloaded sounds).

    bgslibrary\.pixi\envs\default\python.exe -m tools.make_alarm_wav

Hi-lo two-tone 2.9 / 1.9 kHz with odd harmonics, 1.0 s loop, peak -1 dBFS,
16-bit mono 44.1 kHz. The pattern itself lives in alarm.alarm_samples().
"""

import argparse

import mkl_compat  # noqa: F401  (must precede numpy import)
import numpy as np

import alarm


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--output', default=str(alarm.ALARM_WAV))
    args = parser.parse_args(argv)
    samples = alarm.alarm_samples()
    alarm.write_wav(args.output, samples)
    peak = 20 * np.log10(np.abs(samples).max())
    print('{}: {:.3f} s, peak {:.2f} dBFS'.format(args.output, len(samples) / alarm.SAMPLE_RATE, peak))


if __name__ == '__main__':
    main()
