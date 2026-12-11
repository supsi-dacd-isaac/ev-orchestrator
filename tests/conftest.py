import os
import sys

# On macOS, LightGBM and PyTorch load separate OpenMP runtimes in the
# same pytest process. Avoid crashes when both start parallel workers.
if sys.platform == "darwin":
    os.environ.setdefault("OMP_NUM_THREADS", "1")
