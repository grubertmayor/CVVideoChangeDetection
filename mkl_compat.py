"""Select a safe MKL threading layer before NumPy is imported.

The pixi/conda-forge numpy in ``bgslibrary/.pixi/envs/default`` is linked
against MKL 2026.1.0. Its threaded runtime conflicts with the OpenMP runtime
loaded by other native extensions on this machine, so the second ``np.dot``
call crashes with Windows exception 0xc06d007f. Import this module before any
first-party NumPy import to select the sequential MKL layer.

``setdefault`` deliberately leaves an explicitly configured threading layer
untouched in other environments.
"""

import os

os.environ.setdefault('MKL_THREADING_LAYER', 'SEQUENTIAL')
