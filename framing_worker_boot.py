"""Check webcam framing with the person detector in the shared runtime, outside the GUI process."""
from pathlib import Path
import json
import sys

root=Path(__file__).resolve().parent
sys.path.insert(0,str(root))
from mocap.runtime_registry import activate

if __name__=='__main__':
    try:
        activate(root,'shared')
    except (ValueError,OSError,RuntimeError) as error:
        sys.stdout.write(json.dumps(dict(error=str(error)))+'\n');sys.stdout.flush()
        raise SystemExit(1) from None
    from mocap.framing_worker import main
    raise SystemExit(main())
