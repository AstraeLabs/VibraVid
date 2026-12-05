# 05.12.26

import os

# numpy's OpenBLAS (imported by construct, which pywidevine / pyplayready use to read PSSH boxes)
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")