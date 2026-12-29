"""Temporary samples, feature rows and training recipe inputs."""
import csv
import math

from console.capture.smooth_preprocessing import Filter
from console.storage import gesture_dataset as dataset_v3


def defaults(root, count=3):
    root.mkdir()
    for label in range(13):
        with (root / f'{label}.csv').open('w', newline='') as stream:
            writer = csv.writer(stream)
            for sample in range(count):
                writer.writerow([label] + [0.2 * (label + 1) + 0.001 * sample + 0.0001 * i for i in range(200)])


def personal(root, label=0, number=0, training_only=False, duration=0.8):
    length = int(duration * 100) + 1
    raw = [dict(stream_id=f'fixture-{label}-{number}', seq=i, t_us=i*10000,
                gx=0.7+number*.02, gz=0.2+label*.01, flags=0, dropped=0) for i in range(length)]
    return dataset_v3.save_attempt(root, label, {'mode':'manual', 'frames':raw,
              'initial_state':Filter().state, 'max_seconds':3,
              'training_only':training_only}, save_sample=True)


def frames(start=0, count=80, stream='s', strength=.4):
    return [{'stream_id': stream, 'seq': i, 't_us': i*10000, 'gx': strength*math.sin(i/9),
             'gz': strength*.5*math.cos(i/11), 'flags': 0, 'dropped': 0} for i in range(start,start+count)]


def attempt(start=0, count=80, seed=None, **extra):
    return {'mode':'manual','status':'preview','frames':frames(start,count),
            'initial_state':Filter().state if seed is None else seed,'max_seconds':3,**extra}
