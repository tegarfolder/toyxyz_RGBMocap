"""Webcam framing worker: find people in preview frames for the recorder's full-body check.

Runs in its own process (framing_worker_boot.py, shared runtime) so torch and CUDA stay out of the
GUI process. Protocol over stdin/stdout:

  in:  HEADER (width, height, token as little-endian uint32) followed by width*height*3 RGB bytes
  out: one JSON object per line: {"ready": device} once, then {"token", "boxes", "width", "height",
       "brightness"} per frame, or {"error": message} before exiting.
"""
import json
import struct
import sys
from pathlib import Path

HEADER = struct.Struct('<III')
MAX_PIXELS = 4096 * 4096


def load_detector():
    import torch
    import ultralytics.nn.tasks as tasks
    from ultralytics import YOLO
    from .models import BY_KEY, ready
    model = BY_KEY['yolo']
    if not ready(model):
        raise RuntimeError('the person detector (YOLO) is not installed. Run install.cmd')
    path = model.path.resolve()

    def load_checkpoint(weight):
        # Same guarded loader as people tracking: only the registered detector checkpoint.
        if Path(weight).resolve() != path:
            raise ValueError('Unexpected person detector checkpoint')
        return torch.load(path, map_location='cpu', weights_only=False), str(path)
    tasks.torch_safe_load = load_checkpoint
    device = 'cuda:0' if torch.cuda.is_available() else 'cpu'
    if device == 'cpu':
        torch.set_num_threads(2)  # leave CPU for the camera preview and the encoder
    return YOLO(str(path)), device


def read_exact(stream, size):
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            return None
        data += chunk
    return bytes(data)


def send(message):
    sys.stdout.write(json.dumps(message) + '\n')
    sys.stdout.flush()


def main():
    import numpy as np
    try:
        detector, device = load_detector()
    except Exception as error:  # missing model, import or CUDA problems: the recorder still works
        send(dict(error=str(error) or type(error).__name__))
        return 1
    send(dict(ready=device))
    stream = sys.stdin.buffer
    weights = np.array([.299, .587, .114])
    while True:
        header = read_exact(stream, HEADER.size)
        if header is None:
            return 0
        width, height, token = HEADER.unpack(header)
        if not 0 < width * height <= MAX_PIXELS:
            send(dict(error=f'invalid frame size {width}x{height}'))
            return 1
        data = read_exact(stream, width * height * 3)
        if data is None:
            return 0
        image = np.frombuffer(data, np.uint8).reshape(height, width, 3)
        try:
            result = detector.predict(np.ascontiguousarray(image[..., ::-1]), device=device, conf=.35, classes=0,
                                      verbose=False, imgsz=640, max_det=8)[0]
            boxes = [[float(v) for v in row[:5]] for row in result.boxes.data.cpu().numpy()]
        except Exception as error:
            send(dict(error=str(error) or type(error).__name__))
            return 1
        send(dict(token=token, boxes=boxes, width=width, height=height,
                  brightness=float((image @ weights).mean())))
