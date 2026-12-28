"""VideoCabinet의 app.log에서 재생 요청부터 mpv의 첫 playback-restart까지 걸린 시간만 집계한다."""
import argparse
import json
import math
import statistics
from pathlib import Path


def playback_times(lines):
    for line in lines:
        source, marker, value = line.rstrip().partition('INFO 재생 시작 시간: ')
        if not marker or (source and not source.endswith('my_video_manager.playback_timing ')):
            continue
        if not value.endswith('ms') or not value[:-2].isdecimal():
            raise ValueError('재생 시작 시간의 형식이 잘못됐습니다.')
        yield int(value[:-2])


def summary(times):
    values = sorted(times)
    if not values:
        raise ValueError('재생 시작 시간 기록이 없습니다.')
    return {
        'count': len(values),
        'min_ms': values[0],
        'median_ms': round(statistics.median(values), 2),
        'p95_ms': values[math.ceil(0.95 * len(values)) - 1],
        'max_ms': values[-1],
        'over_150_ms': sum(ms > 150 for ms in values),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('log', type=Path, help='앱 데이터 폴더의 logs/app.log')
    parser.add_argument('--last', type=int, help='마지막 N회만 집계합니다. 기록이 부족하면 실패합니다.')
    args = parser.parse_args(argv)
    if args.last is not None and args.last < 1:
        parser.error('--last에는 1 이상의 정수를 지정하세요.')
    try:
        with args.log.open(encoding='utf-8-sig') as log:
            times = list(playback_times(log))
        if args.last is not None:
            if len(times) < args.last:
                parser.error(f'요청한 {args.last}회 중 {len(times)}회만 기록돼 있습니다.')
            times = times[-args.last:]
        print(json.dumps(summary(times)))
    except (OSError, UnicodeError):
        parser.error('UTF-8 앱 로그를 읽을 수 없습니다.')
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
