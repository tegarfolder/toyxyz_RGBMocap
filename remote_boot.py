"""Start Backend Mode or one Remote Mode job using the installed Python."""
from pathlib import Path
import sys

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root))
if len(sys.argv) > 1 and sys.argv[1] == 'serve':
    from mocap.remote.server import main
    raise SystemExit(main())
from mocap.remote.relay import main
raise SystemExit(main(sys.argv[1:]))
