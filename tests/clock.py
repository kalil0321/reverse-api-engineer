"""The time a test measures its work by."""

import sys
import time

# The processor's own time does not count what else the machine runs. Windows only updates it every 16 ms.
clock = time.perf_counter if sys.platform == "win32" else time.process_time
