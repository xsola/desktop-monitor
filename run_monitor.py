"""Run the Monitor client or server from this checkout."""

import sys
from pathlib import Path

if __name__ == "__main__":
    root = Path(__file__).resolve().parent
    sys.path.insert(0, str(root / "src"))
    from desktop_monitor.__main__ import main

    main(project_root=root)
